#!/usr/bin/env bash
#
# switch_embedding_model.sh
# 在宿主机一键执行: 把脚本拷进 ragflow-server 容器再执行,免得手动 docker cp。
#
# 用法:
#   ./switch_embedding_model.sh \
#       --kb-ids id1,id2,id3 \
#       --embd-id text-embedding-v4 \
#       --factory Tongyi-Qianwen \
#       [--tenant-embd-id N] [--dry-run] [--yes]
#
# 假设:
#   - ragflow-server 容器叫 ragflow-server (RAGFLOW_CONTAINER 可覆盖)
#   - 脚本和 switch_embedding_model.py 在同一目录

set -euo pipefail

CONTAINER="${RAGFLOW_CONTAINER:-docker-ragflow-qh}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_LOCAL="$SCRIPT_DIR/switch_embedding_model.py"
PY_REMOTE="/ragflow/switch_embedding_model.py"

if [[ ! -f "$PY_LOCAL" ]]; then
  echo "[!] 找不到 $PY_LOCAL" >&2
  exit 2
fi

if ! docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
  echo "[!] 容器 $CONTAINER 没运行,请先 docker start $CONTAINER" >&2
  exit 2
fi

echo "[+] 拷脚本到容器: $CONTAINER:$PY_REMOTE"
docker cp "$PY_LOCAL" "$CONTAINER:$PY_REMOTE"

echo "[+] 执行: python $PY_REMOTE $*"
echo
docker exec -i "$CONTAINER" python "$PY_REMOTE" "$@"
