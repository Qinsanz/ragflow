#!/usr/bin/env bash
# probe_chunks.sh - 周期采样 ragflow 周边资源状态, 用于关联 chunks-POST 慢请求
#
# 完全只读, 不重启 / 不动 ragflow 服务。
#
# 用法:
#   ./probe_chunks.sh                            # 默认 1Hz, 写 /tmp/probe_<时间戳>.log
#   ./probe_chunks.sh 0.5                        # 2Hz
#   ./probe_chunks.sh 1 /backup/probe.log        # 1Hz, 自定义日志路径
#
# 默认值 (对齐 D:\ragflow\docker\.env 中的端口/密码):
#   MYSQL_CONT=ragflow-mysql              MYSQL_PWD=infini_rag_flow
#   ES_HOST=http://localhost:29200        RAGFLOW_CONT=docker-ragflow-qh
#   MILVUS_CONT=ragflow-milvus
#
# 如果你这台机器把 ES_PORT 改成别的, 在调用时覆盖:
#   ES_HOST=http://localhost:9200 ./probe_chunks.sh
#
# 标准工作流:
#   1) ./probe_chunks.sh &        # 后台跑
#   2) 触发 chunks-POST           # curl 那条接口
#   3) 拿到响应记下耗时和时间
#   4) kill %1                    # 停 probe
#   5) grep "<时间戳>" /tmp/probe_*.log  # 看那一刻系统状态

set -u

INTERVAL="${1:-1}"
LOG="${2:-/tmp/probe_$(date +%Y%m%d_%H%M%S).log}"

MYSQL_CONT="${MYSQL_CONT:-ragflow-mysql}"
MYSQL_PWD="${MYSQL_PWD:-infini_rag_flow}"
ES_HOST="${ES_HOST:-http://localhost:29200}"
ES_USER="${ES_USER:-elastic}"
ES_PASS="${ES_PASS:-infini_rag_flow}"
RAGFLOW_CONT="${RAGFLOW_CONT:-docker-ragflow-qh}"
MILVUS_CONT="${MILVUS_CONT:-ragflow-milvus}"

# 安全阀: 整脚本最长跑这么久 (秒), 防止人忘了 kill 后台跑爆
# 默认 30 分钟; 短测试足够, 想长跑就在调用时覆盖 MAX_RUNTIME
MAX_RUNTIME="${MAX_RUNTIME:-1800}"

# 单次外部命令 (docker exec / curl) 最长允许耗时, 防止 daemon 慢拖累 probe
PER_CMD_TIMEOUT="${PER_CMD_TIMEOUT:-2}"

echo "[probe] interval=${INTERVAL}s, log=$LOG"
echo "[probe] mysql=$MYSQL_CONT  es=$ES_HOST  ragflow=$RAGFLOW_CONT  milvus=$MILVUS_CONT"
echo "[probe] max_runtime=${MAX_RUNTIME}s, per_cmd_timeout=${PER_CMD_TIMEOUT}s"
echo "[probe] Ctrl+C 停止, 或 kill 进程"
echo

# wrap docker exec with explicit timeout
DEXEC() {
    timeout "$PER_CMD_TIMEOUT" docker exec -i "$@" 2>/dev/null
}

# 自动到时间退出 (优雅触发清理)
START_TS=$(date +%s)

# docker stats 是 streaming 接口, 单独后台开一个, 1Hz 自然刷新, 比循环 --no-stream 快
(
    docker stats --format '{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}' \
        "$RAGFLOW_CONT" "$MYSQL_CONT" "$MILVUS_CONT" 2>/dev/null \
        | while IFS= read -r line; do
            echo "[$(date '+%H:%M:%S.%3N')] docker $line"
        done
) >> "${LOG}.docker" 2>&1 &
DSTATS_PID=$!

cleanup() {
    echo
    echo "[probe] stopping..."
    kill "$DSTATS_PID" 2>/dev/null
    echo "[probe] done."
    echo "[probe] main log:   $LOG"
    echo "[probe] docker log: ${LOG}.docker"
    exit 0
}
trap cleanup INT TERM

while true; do
    # 安全阀: 跑够 MAX_RUNTIME 自动停, 避免忘记 kill 跑一夜
    NOW=$(date +%s)
    if (( NOW - START_TS >= MAX_RUNTIME )); then
        echo "[probe] reached MAX_RUNTIME=${MAX_RUNTIME}s, auto-stopping"
        cleanup
    fi

    TS=$(date '+%Y-%m-%dT%H:%M:%S.%3N')

    # ----- MySQL: 连接数 + 慢查计数 + 当前 >=1s 的长查询 -----
    MY=$(DEXEC "$MYSQL_CONT" mysql -uroot -p"$MYSQL_PWD" -N -s <<'SQL'
SELECT CONCAT(
    'conn=', (SELECT VARIABLE_VALUE FROM performance_schema.global_status WHERE VARIABLE_NAME='Threads_connected'),
    ' run=',  (SELECT VARIABLE_VALUE FROM performance_schema.global_status WHERE VARIABLE_NAME='Threads_running'),
    ' max=',  (SELECT VARIABLE_VALUE FROM performance_schema.global_status WHERE VARIABLE_NAME='Max_used_connections'),
    ' slow=', (SELECT VARIABLE_VALUE FROM performance_schema.global_status WHERE VARIABLE_NAME='Slow_queries'),
    ' aborted=', (SELECT VARIABLE_VALUE FROM performance_schema.global_status WHERE VARIABLE_NAME='Aborted_connects'),
    ' lockwait=', (SELECT VARIABLE_VALUE FROM performance_schema.global_status WHERE VARIABLE_NAME='Innodb_row_lock_waits')
);
SELECT CONCAT(' long=[id=', id, ' t=', time, 's state=', state, ' q=', LEFT(REPLACE(REPLACE(IFNULL(info,''),'\n',' '),'\t',' '), 120), ']')
  FROM information_schema.processlist
  WHERE command NOT IN ('Sleep', 'Daemon', 'Binlog Dump GTID')
    AND user NOT IN ('event_scheduler')
    AND state != 'Waiting on empty queue'
    AND time >= 1
  ORDER BY time DESC LIMIT 5;
SQL
)
    MY_ONE=$(echo "$MY" | tr '\n' ' ' | sed 's/  */ /g')
    echo "[$TS] mysql $MY_ONE" >> "$LOG"

    # ----- ES: cluster health + 异常 thread pool -----
    EH=$(curl -sS -u "$ES_USER:$ES_PASS" --max-time "$PER_CMD_TIMEOUT" "$ES_HOST/_cluster/health" 2>/dev/null | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print('status={} shards={} init={} reloc={} pending={} unassigned={}'.format(
        d.get('status'), d.get('active_shards'), d.get('initializing_shards'),
        d.get('relocating_shards'), d.get('number_of_pending_tasks'),
        d.get('unassigned_shards')))
except Exception as e:
    print('err={}'.format(e))
" 2>/dev/null)
    echo "[$TS] es $EH" >> "$LOG"

    TP=$(curl -sS -u "$ES_USER:$ES_PASS" --max-time "$PER_CMD_TIMEOUT" "$ES_HOST/_cat/thread_pool?v&h=name,active,queue,rejected" 2>/dev/null \
        | awk 'NR>1 && ($2+0>0 || $3+0>0 || $4+0>0) {printf "%s(a=%s q=%s r=%s) ", $1, $2, $3, $4}')
    [[ -n "$TP" ]] && echo "[$TS] es-tp $TP" >> "$LOG"

    # ----- Milvus 健康 (容器内 health 端口默认 9091) -----
    # 如果 MILVUS_CONT 不存在或没有 curl, 这里会快速失败, 不影响后续步骤
    if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$MILVUS_CONT"; then
        MS=$(DEXEC "$MILVUS_CONT" curl -sS --max-time "$PER_CMD_TIMEOUT" "http://localhost:9091/healthz" | head -c 80)
        [[ -n "$MS" ]] && echo "[$TS] milvus health=$MS" >> "$LOG"
    fi

    # ----- OS: loadavg + vmstat run queue + 阻塞 -----
    LA=$(cat /proc/loadavg 2>/dev/null | awk '{print "load1="$1" load5="$2" load15="$3}')
    VM=$(vmstat 1 2 2>/dev/null | tail -1 | awk '{printf "r=%s b=%s us=%s sy=%s id=%s wa=%s", $1,$2,$13,$14,$15,$16}')
    echo "[$TS] os $LA $VM" >> "$LOG"

    # ----- 容器内 python 主进程 (ragflow_server) 的线程 / fd 数 -----
    PYINFO=$(DEXEC "$RAGFLOW_CONT" sh -c '
        for pid in $(pgrep -f "ragflow_server.py" 2>/dev/null); do
            nthr=$(ls /proc/$pid/task 2>/dev/null | wc -l)
            nfd=$(ls /proc/$pid/fd 2>/dev/null | wc -l)
            echo "pid=$pid threads=$nthr fd=$nfd"
        done
    ' | tr '\n' '|')
    [[ -n "$PYINFO" ]] && echo "[$TS] ragflow_server $PYINFO" >> "$LOG"

    # ----- TCP established 连接计数 (容器内视角): ragflow → mysql/es/milvus 各几条 -----
    # host 上 ss 看不到 docker bridge 内部到 mysql/es 的连接, 必须 docker exec 进去看。
    # 容器内 ss 通常没装, 用 /proc/net/tcp 自己解析端口号。
    TCP=$(DEXEC "$RAGFLOW_CONT" sh -c '
        awk "
            /^ *[0-9]+:/ {
                # /proc/net/tcp 的 rem_address 是 IP:PORT 十六进制, 第 3 列
                split(\$3, a, \":\")
                p = strtonum(\"0x\" a[2])
                # st (state) 第 4 列, 01 = ESTABLISHED
                if (\$4 == \"01\") {
                    if (p == 3306) mysql++
                    else if (p == 9200) es++
                    else if (p == 19530) milvus++
                    else if (p == 6379) redis++
                }
            }
            END { printf \"mysql=%d es=%d milvus=%d redis=%d\", mysql+0, es+0, milvus+0, redis+0 }
        " /proc/net/tcp
    ' 2>/dev/null)
    echo "[$TS] tcp $TCP" >> "$LOG"

    sleep "$INTERVAL"
done
