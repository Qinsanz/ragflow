#!/usr/bin/env bash
#
# batch_start_parsing.sh
# 按批触发 ragflow 文档解析: 一次 N 个 doc, 等这批解析完再开下一批,
# 用来控制解析峰值, 方便测试 / 控制 GPU 占用 / 灰度验证。
#
# 用法:
#   ./batch_start_parsing.sh --kb-id <id>                       # dry-run, 只看候选
#   ./batch_start_parsing.sh --kb-id <id> --apply               # 真的跑
#   ./batch_start_parsing.sh --kb-id <id> --apply --batch 50    # 每批 50
#   ./batch_start_parsing.sh --kb-id <id> --apply --status 0    # 只跑 UNSTART
#
# 选项:
#   --kb-id <id>            必填, 目标知识库
#   --apply                 真的发起解析, 不带就是 dry-run
#   --batch <N>             每批大小, 默认 100
#   --status <list>         候选 run 状态, 默认 "0,2,4" (UNSTART/CANCEL/FAIL)
#                           "0"=UNSTART "1"=RUNNING "2"=CANCEL "3"=DONE "4"=FAIL
#   --poll-interval <s>     轮询间隔秒, 默认 5
#   --max-wait <s>          单批最长等待秒, 超时报错退出, 默认 7200 (2h)
#   --base <url>            ragflow API base, 默认 http://localhost:9380
#   --api-key <token>       Bearer token, 也可走 RAGFLOW_API_KEY 环境变量
#   --limit <N>             总共最多处理多少个 doc, 默认无限
#   -y | --yes              跳过 --apply 的二次确认
#   -h | --help             显示本帮助
#
# 环境变量:
#   RAGFLOW_API_KEY         Bearer token (优先级低于 --api-key)
#   MYSQL_CONTAINER         默认 ragflow-mysql
#   MYSQL_PASSWORD          默认 infini_rag_flow
#   MYSQL_DBNAME            默认 rag_flow
#
# 退出码:
#   0  正常跑完
#   1  参数错误 / 鉴权失败 / 其他错误
#   2  单批等待超时
#   130 Ctrl+C 中断 (会先打印已完成进度)

set -euo pipefail

MYSQL_CONTAINER="${MYSQL_CONTAINER:-ragflow-mysql}"
MYSQL_PASSWORD="${MYSQL_PASSWORD:-infini_rag_flow}"
MYSQL_DBNAME="${MYSQL_DBNAME:-rag_flow}"

KB_ID=""
APPLY=0
ASSUME_YES=0
BATCH=100
STATUS_LIST="0,2,4"
POLL_INTERVAL=5
MAX_WAIT=7200
BASE="http://localhost:9380"
API_KEY="${RAGFLOW_API_KEY:-}"
TOTAL_LIMIT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --kb-id)         KB_ID="$2"; shift 2 ;;
    --apply)         APPLY=1; shift ;;
    -y|--yes)        ASSUME_YES=1; shift ;;
    --batch)         BATCH="$2"; shift 2 ;;
    --status)        STATUS_LIST="$2"; shift 2 ;;
    --poll-interval) POLL_INTERVAL="$2"; shift 2 ;;
    --max-wait)      MAX_WAIT="$2"; shift 2 ;;
    --base)          BASE="${2%/}"; shift 2 ;;
    --api-key)       API_KEY="$2"; shift 2 ;;
    --limit)         TOTAL_LIMIT="$2"; shift 2 ;;
    -h|--help)       sed -n '2,40p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done

[[ -z "$KB_ID" ]] && { echo "missing --kb-id" >&2; exit 1; }
if [[ $APPLY -eq 1 && -z "$API_KEY" ]]; then
  echo "missing --api-key (or RAGFLOW_API_KEY env) — apply 模式必须有 token" >&2; exit 1
fi
[[ "$BATCH" =~ ^[0-9]+$ ]] && (( BATCH > 0 )) || { echo "--batch 必须是正整数" >&2; exit 1; }

# 把 "0,2,4" 转成 SQL IN clause
STATUS_IN=$(echo "$STATUS_LIST" | awk -F, '{
  for (i=1; i<=NF; i++) { gsub(/ /,"",$i); printf "%s'\''%s'\''", (i>1?",":""), $i }
}')

echo "[+] kb_id:          $KB_ID"
echo "[+] base url:       $BASE"
echo "[+] batch size:     $BATCH"
echo "[+] candidate run:  IN ($STATUS_IN)"
echo "[+] poll interval:  ${POLL_INTERVAL}s   max-wait/batch: ${MAX_WAIT}s"
echo "[+] total limit:    $([[ $TOTAL_LIMIT -gt 0 ]] && echo $TOTAL_LIMIT || echo '<无限>')"
echo "[+] mode:           $([[ $APPLY -eq 1 ]] && echo APPLY || echo dry-run)"
echo

mysql_q() {
  docker exec -i "$MYSQL_CONTAINER" \
    mysql --default-character-set=utf8mb4 -uroot -p"$MYSQL_PASSWORD" \
    -D "$MYSQL_DBNAME" -N -B -e "$1" 2>/dev/null
}

# --- 1. 诊断 / 候选总览 ---
total_candidate=$(mysql_q "SELECT COUNT(*) FROM document WHERE kb_id='$KB_ID' AND run IN ($STATUS_IN);")
running_now=$(mysql_q "SELECT COUNT(*) FROM document WHERE kb_id='$KB_ID' AND run='1';")
done_now=$(mysql_q "SELECT COUNT(*) FROM document WHERE kb_id='$KB_ID' AND run='3';")

echo "=== 当前 KB 状态 ==="
printf "  candidate (待跑)    %s\n" "$total_candidate"
printf "  running   (跑着)    %s\n" "$running_now"
printf "  done      (已完成)  %s\n" "$done_now"
echo

if [[ "$total_candidate" == "0" ]]; then
  echo "[i] 没有候选 doc, 直接退出。"
  exit 0
fi
if [[ "$running_now" != "0" ]]; then
  echo "[!] 当前还有 $running_now 个 doc 处于 RUNNING, 脚本会等它们一起完成才发下一批。"
fi

PLANNED=$total_candidate
if [[ $TOTAL_LIMIT -gt 0 && $TOTAL_LIMIT -lt $PLANNED ]]; then
  PLANNED=$TOTAL_LIMIT
fi
batches=$(( (PLANNED + BATCH - 1) / BATCH ))
echo "[+] 计划处理 $PLANNED 个 doc, 约 $batches 批 (每批 $BATCH)。"
echo

if [[ $APPLY -eq 0 ]]; then
  echo "=== 前 10 个候选 doc (dry-run 预览) ==="
  mysql_q "
    SELECT id, run, LEFT(name, 50) AS name
      FROM document
     WHERE kb_id='$KB_ID' AND run IN ($STATUS_IN)
     ORDER BY create_time ASC
     LIMIT 10;" | column -t -s $'\t'
  echo
  echo "[i] dry-run 模式, 没动数据。要执行: $0 --kb-id $KB_ID --apply"
  exit 0
fi

# --- 2. 确认 ---
if [[ $ASSUME_YES -eq 0 ]]; then
  echo "!!! 即将对 KB=$KB_ID 触发 $PLANNED 个 doc 解析, 每批 $BATCH。"
  read -r -p "继续? 输入 yes 回车: " ans
  [[ "$ans" == "yes" ]] || { echo "abort"; exit 0; }
fi
echo

# --- 3. 主循环 ---
processed=0
batch_no=0
START_TS=$(date +%s)

# Ctrl+C 时打个进度
on_int() {
  echo
  echo "[!] 收到中断, 已发起 $processed/$PLANNED 个 doc, 后台正在跑的 doc 不受影响。"
  exit 130
}
trap on_int INT

while :; do
  remain=$(( PLANNED - processed ))
  (( remain <= 0 )) && break
  this_batch=$(( remain < BATCH ? remain : BATCH ))
  batch_no=$(( batch_no + 1 ))

  # 取候选 doc_id (按 create_time 升序, 稳定可重入)
  ids_raw=$(mysql_q "
    SELECT id FROM document
     WHERE kb_id='$KB_ID' AND run IN ($STATUS_IN)
     ORDER BY create_time ASC
     LIMIT $this_batch;")

  if [[ -z "$ids_raw" ]]; then
    echo "[+] 没有更多候选 doc, 提前结束。"
    break
  fi

  # 拼 JSON 数组
  ids_json=$(echo "$ids_raw" | awk 'NF { printf "%s\"%s\"", (NR>1?",":""), $1 }')
  ids_count=$(echo "$ids_raw" | grep -c .)

  echo "=== batch #$batch_no  size=$ids_count  (已发 $processed / $PLANNED) ==="

  # 调 SDK chunks 接口
  resp=$(curl -sS -X POST \
    -H "Authorization: Bearer $API_KEY" \
    -H "Content-Type: application/json" \
    --data "{\"document_ids\":[$ids_json]}" \
    "$BASE/api/v1/datasets/$KB_ID/chunks" || true)

  # 简单校验返回
  if echo "$resp" | grep -q '"code"[[:space:]]*:[[:space:]]*0'; then
    echo "[+] API 已接收, 等待这批解析完..."
  else
    echo "[!] API 返回异常, 终止:"
    echo "    $resp"
    exit 1
  fi

  # 把这批 id 落成 SQL IN clause
  ids_sql=$(echo "$ids_raw" | awk 'NF { printf "%s'\''%s'\''", (NR>1?",":""), $1 }')

  # --- 4. 轮询这批直到没有 RUNNING ---
  wait_start=$(date +%s)
  while :; do
    still_running=$(mysql_q "
      SELECT COUNT(*) FROM document
       WHERE id IN ($ids_sql) AND run='1';")
    if [[ "$still_running" == "0" ]]; then
      break
    fi
    elapsed=$(( $(date +%s) - wait_start ))
    if (( elapsed > MAX_WAIT )); then
      echo "[!] 等待超时 (${MAX_WAIT}s), 仍有 $still_running 个 RUNNING, 退出。"
      echo "    可手动看 ragflow-server / executor 日志, 或调高 --max-wait。"
      exit 2
    fi
    printf "\r    [waiting] running=%s  elapsed=%ss" "$still_running" "$elapsed"
    sleep "$POLL_INTERVAL"
  done
  printf "\r%-60s\r" " "

  # 这批最终结果统计
  batch_stats=$(mysql_q "
    SELECT
      SUM(run='3') AS done_cnt,
      SUM(run='4') AS fail_cnt,
      SUM(run NOT IN ('3','4')) AS other_cnt
    FROM document WHERE id IN ($ids_sql);")
  echo "[+] batch #$batch_no 完成: $batch_stats   (done / fail / other)"
  echo

  processed=$(( processed + ids_count ))
done

ELAPSED=$(( $(date +%s) - START_TS ))
echo "=== 全部完成 ==="
echo "  发起 doc 数:  $processed"
echo "  批次数:       $batch_no"
echo "  总耗时:       ${ELAPSED}s"
echo
mysql_q "
  SELECT
    SUM(run='0') AS unstart,
    SUM(run='1') AS running,
    SUM(run='2') AS cancel,
    SUM(run='3') AS done,
    SUM(run='4') AS fail
  FROM document WHERE kb_id='$KB_ID';" | column -t
echo
echo "[OK]"
