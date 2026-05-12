#!/usr/bin/env bash
# 补救 Milvus 旧维度 collection 清理 (load + delete)
set -euo pipefail

CONTAINER="${RAGFLOW_CONTAINER:-docker-ragflow-qh}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_LOCAL="$SCRIPT_DIR/fix_milvus_d4096_delete.py"
PY_REMOTE="/ragflow/fix_milvus_d4096_delete.py"

if [[ ! -f "$PY_LOCAL" ]]; then
  echo "[!] 找不到 $PY_LOCAL" >&2; exit 2
fi

docker cp "$PY_LOCAL" "$CONTAINER:$PY_REMOTE"
docker exec -i "$CONTAINER" python "$PY_REMOTE" "$@"
