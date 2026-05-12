#!/usr/bin/env bash
#
# purge_parsing_queue.sh
# 清空 ragflow 解析任务的 Redis Stream + PEL,顺手清掉 *-cancel 残留 key。
#
# 用法:
#   ./purge_parsing_queue.sh              # 仅诊断,不动数据
#   ./purge_parsing_queue.sh --apply      # 真的清
#   ./purge_parsing_queue.sh --apply -y   # 跳过确认
#
# 假设:
#   - redis 容器名为 ragflow-redis (可用 REDIS_CONTAINER 环境变量覆盖)
#   - redis 密码统一为 infini_rag_flow (可用 REDIS_PASSWORD 环境变量覆盖)

set -euo pipefail

REDIS_CONTAINER="${REDIS_CONTAINER:-ragflow-redis}"
PASS="${REDIS_PASSWORD:-infini_rag_flow}"
# 这套环境实际用 db=2 (service_conf.yaml redis.db 或 REDIS_DB 环境变量改过)
# ragflow 代码默认是 db=1 (redis_conn.py:127),线上若不一致用 REDIS_DB=N 覆盖
REDIS_DB="${REDIS_DB:-2}"
GROUP_NAME="rag_flow_svr_task_broker"
QUEUES=("rag_flow_svr_queue" "rag_flow_svr_queue_1")

APPLY=0
ASSUME_YES=0
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    -y|--yes) ASSUME_YES=1 ;;
    -h|--help)
      sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown arg: $arg" >&2; exit 2 ;;
  esac
done

echo "[+] redis container: $REDIS_CONTAINER"
echo "[+] redis db:        $REDIS_DB"
echo

rcli() {
  docker exec "$REDIS_CONTAINER" redis-cli --no-auth-warning -a "$PASS" -n "$REDIS_DB" "$@"
}

# --- 1. 诊断 ---
echo "=== 当前队列状态 ==="
for q in "${QUEUES[@]}"; do
  exists=$(rcli EXISTS "$q" || echo 0)
  if [[ "$exists" == "0" ]]; then
    printf "%-28s  (stream 不存在)\n" "$q"
    continue
  fi
  xlen=$(rcli XLEN "$q" 2>/dev/null || echo "?")
  pending_line=$(rcli XPENDING "$q" "$GROUP_NAME" 2>/dev/null | head -1 || echo "0")
  printf "%-28s  XLEN=%-8s  PEL=%s\n" "$q" "$xlen" "$pending_line"
done

cancel_keys=$(rcli --scan --pattern '*-cancel' 2>/dev/null | wc -l | tr -d ' ')
echo "*-cancel 残留 key 数: $cancel_keys"
echo

if [[ $APPLY -eq 0 ]]; then
  echo "[i] dry-run 模式,未做任何修改。要执行清理: $0 --apply"
  exit 0
fi

# --- 2. 确认 ---
if [[ $ASSUME_YES -eq 0 ]]; then
  echo "!!! 即将 DEL 上述两条 stream + 清掉所有 *-cancel key。"
  echo "!!! 请先确认 ragflow-server / executor 已停止 (docker ps | grep ragflow)。"
  read -r -p "继续? 输入 yes 回车: " ans
  [[ "$ans" == "yes" ]] || { echo "abort"; exit 0; }
fi

# --- 3. 清理 ---
echo
echo "=== 清理中 ==="
for q in "${QUEUES[@]}"; do
  res=$(rcli DEL "$q" 2>/dev/null || echo 0)
  echo "DEL $q -> $res"
done

if [[ "$cancel_keys" != "0" ]]; then
  # 一批一批 DEL,避免命令行过长
  rcli --scan --pattern '*-cancel' \
    | xargs -r -n 500 docker exec -i "$REDIS_CONTAINER" \
        redis-cli --no-auth-warning -a "$PASS" -n "$REDIS_DB" DEL >/dev/null
  echo "DEL *-cancel  -> $cancel_keys 个"
fi

# --- 4. 验证 ---
echo
echo "=== 清理后状态 ==="
for q in "${QUEUES[@]}"; do
  exists=$(rcli EXISTS "$q" || echo 0)
  printf "%-28s  EXISTS=%s\n" "$q" "$exists"
done
remain=$(rcli --scan --pattern '*-cancel' 2>/dev/null | wc -l | tr -d ' ')
echo "*-cancel 残留: $remain"
echo
echo "[OK] 队列已清。下一步:刷 MySQL 把 document.run='1' 改成 '2',再 docker start ragflow-server"
