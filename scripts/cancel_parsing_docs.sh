#!/usr/bin/env bash
#
# cancel_parsing_docs.sh
# 把 MySQL 里 document.run='1' (RUNNING) 的文档强制改成 '2' (CANCEL),
# 并清掉这些 doc 的未完成 task,避免 update_progress 线程把它们再捞起来。
#
# 用法:
#   ./cancel_parsing_docs.sh                    # 仅诊断,统计要改的行数
#   ./cancel_parsing_docs.sh --apply            # 真的改,带交互确认
#   ./cancel_parsing_docs.sh --apply -y         # 跳过确认
#   ./cancel_parsing_docs.sh --kb-id <id>       # 限定单个知识库
#
# 默认连 ragflow-mysql 容器 (库 rag_flow / 密码 infini_rag_flow)。
# 用 MYSQL_CONTAINER / MYSQL_PASSWORD / MYSQL_DBNAME 环境变量覆盖。

set -euo pipefail

MYSQL_CONTAINER="${MYSQL_CONTAINER:-ragflow-mysql}"
MYSQL_PASSWORD="${MYSQL_PASSWORD:-infini_rag_flow}"
MYSQL_DBNAME="${MYSQL_DBNAME:-rag_flow}"

APPLY=0
ASSUME_YES=0
KB_ID=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) APPLY=1; shift ;;
    -y|--yes) ASSUME_YES=1; shift ;;
    --kb-id) KB_ID="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

echo "[+] mysql container: $MYSQL_CONTAINER"
echo "[+] db:              $MYSQL_DBNAME"
[[ -n "$KB_ID" ]] && echo "[+] kb_id 范围:     $KB_ID" || echo "[+] kb_id 范围:     <全库>"
echo

mysql_q() {
  docker exec -i "$MYSQL_CONTAINER" \
    mysql --default-character-set=utf8mb4 -uroot -p"$MYSQL_PASSWORD" \
    -D "$MYSQL_DBNAME" -N -B -e "$1" 2>/dev/null
}

KB_FILTER=""
KB_FILTER_TASK=""
if [[ -n "$KB_ID" ]]; then
  KB_FILTER="AND kb_id = '$KB_ID'"
  KB_FILTER_TASK="AND doc_id IN (SELECT id FROM document WHERE kb_id = '$KB_ID')"
fi

# --- 1. 诊断 ---
echo "=== 当前状态 ==="
running_cnt=$(mysql_q "SELECT COUNT(*) FROM document WHERE run='1' $KB_FILTER;")
echo "document.run='1' (RUNNING) 总数: $running_cnt"

# 按 KB 拆开看分布
if [[ -z "$KB_ID" ]]; then
  echo "--- 按 KB 分布 (Top 10) ---"
  mysql_q "
    SELECT d.kb_id, k.name, COUNT(*) AS running
      FROM document d LEFT JOIN knowledgebase k ON k.id = d.kb_id
     WHERE d.run = '1'
     GROUP BY d.kb_id, k.name
     ORDER BY running DESC
     LIMIT 10;" | column -t -s $'\t'
fi

unfinished_task=$(mysql_q "
  SELECT COUNT(*) FROM task
   WHERE progress < 1
     AND doc_id IN (SELECT id FROM document WHERE run='1' $KB_FILTER);")
echo
echo "对应未完成 task 数: $unfinished_task"
echo

if [[ $APPLY -eq 0 ]]; then
  echo "[i] dry-run 模式,未做任何修改。要执行: $0 --apply${KB_ID:+ --kb-id $KB_ID}"
  exit 0
fi

if [[ "$running_cnt" == "0" ]]; then
  echo "[i] 没有需要取消的文档,退出。"
  exit 0
fi

# --- 2. 确认 ---
if [[ $ASSUME_YES -eq 0 ]]; then
  echo "!!! 即将把 $running_cnt 条 document.run 从 '1' 改成 '2',并删除 $unfinished_task 条未完成 task。"
  echo "!!! 请确认 ragflow-server / executor 已停止 (避免 update_progress 同时回写)。"
  read -r -p "继续? 输入 yes 回车: " ans
  [[ "$ans" == "yes" ]] || { echo "abort"; exit 0; }
fi

# --- 3. 执行 ---
echo
echo "=== 更新中 ==="
TS_MS=$(($(date +%s) * 1000))
TS_DT=$(date '+%Y-%m-%d %H:%M:%S')

# 全部塞进一个 mysql session,ROW_COUNT() 才能拿到真实影响行数
result=$(mysql_q "
  UPDATE document
     SET run = '2',
         progress = 0,
         progress_msg = CONCAT(IFNULL(progress_msg,''), '\nmanually cancelled at $TS_DT'),
         update_time = $TS_MS,
         update_date = '$TS_DT'
   WHERE run = '1' $KB_FILTER;
  SELECT CONCAT('UPDATED=', ROW_COUNT());

  DELETE FROM task
   WHERE progress < 1
     AND doc_id IN (SELECT id FROM document WHERE run = '2' $KB_FILTER);
  SELECT CONCAT('DELETED=', ROW_COUNT());
")
echo "$result"

# --- 4. 验证 ---
echo
echo "=== 完成后状态 ==="
mysql_q "
  SELECT 'document.run=1 剩余' AS metric, COUNT(*) AS cnt FROM document WHERE run='1' $KB_FILTER
  UNION ALL
  SELECT 'document.run=2 总计',          COUNT(*)         FROM document WHERE run='2' $KB_FILTER
  UNION ALL
  SELECT '未完成 task 残留',              COUNT(*)         FROM task
   WHERE progress<1 AND doc_id IN (SELECT id FROM document WHERE 1=1 $KB_FILTER);
" | column -t -s $'\t'

echo
echo "[OK] DB 状态已刷。现在可以 docker start ragflow-server 了。"
