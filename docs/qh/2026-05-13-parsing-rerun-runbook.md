# 解析任务重跑 Runbook

> 最后更新:2026-05-13
> 场景:全量 / 部分 KB 重新解析(向量维度切换、embedding 模型变更、批量失败重跑)
>
> 配合阅读:
> - [2026-05-13-parsing-throughput-optimization.html](2026-05-13-parsing-throughput-optimization.html) — 优化原理与事故复盘
> - [2026-03-17-custom-build-deploy.md](2026-03-17-custom-build-deploy.md) — task_executor 并发数调优章节

---

## 适用场景

| 场景 | 触发条件 | 重跑范围 |
|---|---|---|
| **维度切换** | 切了 embedding 模型(如 4096 → 1024 维) | 全量(已 done 的也要,因为 Milvus drop 后旧向量无效) |
| **配置切换** | 改了 PDF 解析器(deepdoc → deepseek-ocr2 / mineru) | 全量 |
| **批量失败** | 大量 doc 状态是 `4`(fail) | 仅 fail 状态(`--status 4`) |
| **被中断** | nohup 中途被 kill / 服务挂了 | cancel + unstart(`--status "0,2,4"`,默认) |
| **特定 KB** | 某个 KB 单独有问题 | `--kb-id <id>` 限定 |

---

## 前置检查(跑之前必看)

### 1. 后端 OCR 服务健康

如果用 `deepseek-ocr2` 这种外部 vLLM 服务:

```bash
# 看 8 个 worker python 进程是否在
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv | head -10

# 看 GPU 是不是都被加载了模型 (显存 ~44 GB/张是模型常驻)
nvidia-smi --query-gpu=memory.used --format=csv,noheader
```

如果有 worker 不在,先让同事重启 OCR 服务。否则会出现 `Background loop has errored already` 一类 500 错误。

### 2. Milvus collection 维度对齐

```bash
# 在 ragflow 容器内查 Milvus collection
docker exec docker-ragflow-qh python3 -c "
from pymilvus import connections, utility
connections.connect(host='ragflow-milvus', port='29530')
print(utility.list_collections())
"
```

如果 KB 配的 embedding 是 1024 维,但 Milvus 里有 `*_d4096` collection,**必须先做 `refresh_doc_fields` rebuild_milvus**:

```bash
curl --location --request POST 'http://127.0.0.1:39380/api/v1/maintenance/refresh_doc_fields' \
  --header 'Authorization: Bearer ragflow-DnEYq5R0mwy4ecrATy7s9TuHS3grtU7cDEP9Lvy8gzY' \
  --header 'Content-Type: application/json' \
  --data '{
    "tenant_id": "<TENANT_ID>",
    "rebuild_milvus": true,
    "confirm_token": "<TENANT_ID>"
  }'
```

`confirm_token` 必须 == `sorted(tenant_ids).join(",")`,单租户就等于 tenant_id。

### 3. ES 索引设置

法律法规 KB 这种大体量(> 10000 doc)会撞 ES 默认 `index.max_result_window=10000`:

```bash
docker exec ragflow-es curl -s -X PUT \
  'http://localhost:9200/ragflow_*/_settings' \
  -H 'Content-Type: application/json' \
  -u elastic:infini_rag_flow \
  -d '{"index.max_result_window": 50000}'
```

### 4. 系统层防护(撞墙时不死整机)

```bash
# swappiness=1 (生产服务器必备, Ubuntu 默认 60 不适合)
echo 1 > /proc/sys/vm/swappiness
echo 'vm.swappiness=1' >> /etc/sysctl.conf

# 关 swap (可选, 撞墙直接 OOM kill 单进程而不是僵死整机)
swapoff -a 
free -h | grep Swap   # 应为 0
```

---

## 决策矩阵:用哪个 compose 配置

| 场景 | compose 文件 | WS × MCT × VISION_OCR | 总并发 | 内存峰值 |
|---|---|---|---|---|
| 日常用户访问 | `docker-compose-qh.yml` | 1 × 5 × 1 | 5 | ~5 GB |
| 中等批量(几千 doc) | `docker-compose-qh.yml` 改 `--workers=4` 即可 | 4 × 2 × 4 | 32 | ~10 GB |
| **大批量重跑(几万 doc, GPU LB 后端)** | **`docker-compose-qh-zy.yml`** | **8 × 2 × 8** | **128** | **~15~20 GB** |
| 跑挂过的危险版 | (不要用) | 8 × 5 × 8 | 320 | 40+ GB,容易 OOM |

激进版的关键不是 `--workers=8`,而是 **`MAX_CONCURRENT_TASKS=2`**(显式降下来,代码默认 5)。这一项让 ragflow 单容器内存峰值削 2.5 倍。

---

## 完整 SOP

### Step 0: 准备 docker-compose-qh-zy.yml(首次部署 / 拉新代码后)

```bash
cd /data/project/ragflow/docker
# 看仓库代码是否包含 page 并发支持
grep -c VISION_OCR_CONCURRENCY ../deepdoc/parser/pdf_parser.py   # 应 >= 1
ls docker-compose-qh-zy.yml   # 应存在
```

如果文件不存在,从仓库 / 上次部署 copy 过来。文件内容参考 git 仓库 `docker/docker-compose-qh-zy.yml`。

**注意 mount 路径**:仓库版本是 `../deepdoc/parser/pdf_parser.py`(相对路径,指向仓库源码)。如果代码改动还没 git pull 到服务器,临时改成 `/backup/pdf_parser.py` 走临时目录。

### Step 1: 停掉当前任何 batch + 清状态

```bash
# 杀所有 batch_start_parsing.sh 脚本
pkill -f batch_start_parsing.sh
sleep 2
ps aux | grep batch_start_parsing | grep -v grep   # 应为空


# 杀所有 start_guifan.sh 脚本
pkill -f start_guifan.sh
sleep 1
ps -ef | grep -E 'start_guifan|batch_start_parsing' | grep -v grep


# RUNNING → CANCEL (改 MySQL)
bash /backup/cancel_parsing_docs.sh --apply -y

# 清 Redis 队列残留 task
bash /backup/purge_parsing_queue.sh --apply -y
```

### Step 2(可选): 全量重跑的话,把 done 也改 cancel

**仅在维度切换 / 配置切换场景做**。批量失败重跑不要做。

```bash
docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -D rag_flow -e \
  "UPDATE document SET run='2', progress=0, chunk_num=0, token_num=0
    WHERE kb_id IN ('<KB1>','<KB2>','<KB3>') AND run IN ('0','3','4');"
```

### Step 3: 重启 ragflow 容器(强烈推荐)

为啥要重启:`pkill` + `cancel` + `purge` 只清了脚本和数据库 + Redis,**task_executor 内存里的 in-flight task 还在跑**。重启容器才能彻底中断。

```bash
docker restart docker-ragflow-qh
sleep 30
```

### Step 4: 切换 compose 配置(可选)

如果需要切到激进版:

```bash
cd /data/project/ragflow/docker
docker compose -f docker-compose-qh.yml down
docker compose -f docker-compose-qh-zy.yml up -d
sleep 30
```

如果已经在跑 zy.yml,跳过这步。

### Step 5: 验证环境

```bash
# 容器 Up
docker ps | grep ragflow-qh

# 环境变量进去了
docker exec docker-ragflow-qh env | grep -E 'VISION_OCR|MAX_CONCURRENT'
# 期望(激进版): VISION_OCR_CONCURRENCY=8 / MAX_CONCURRENT_TASKS=2

# task_executor 数量(根据 --workers 决定)
docker exec docker-ragflow-qh ps -ef | grep task_executor.py | grep -v grep | wc -l

# server 响应
curl -m 5 http://127.0.0.1:39380/v1/system/version
# 期望: {"code":401, ...} 表示在线
```

### Step 6: 再做一次 cancel + purge(防止重启过程残留)

```bash
bash /backup/cancel_parsing_docs.sh --apply -y
bash /backup/purge_parsing_queue.sh --apply -y
```

### Step 7: 启动 batch_start_parsing.sh

```bash
cd /backup
export RAGFLOW_API_KEY=ragflow-DnEYq5R0mwy4ecrATy7s9TuHS3grtU7cDEP9Lvy8gzY

LOGDIR=/backup/batch_parse_$(date +%Y%m%d_%H%M%S)
mkdir -p "$LOGDIR"

# 改成你要跑的 KB ID 列表 (注释里写中文名方便辨认)
KB_LIST=(
  "facee27c4ad011f1b64309feed90b974"   # 法律法规
  "3e9833be4ad111f1b64309feed90b974"   # 规范
)

for KB in "${KB_LIST[@]}"; do
  nohup bash /backup/batch_start_parsing.sh \
    --kb-id "$KB" --apply -y \
    --base http://127.0.0.1:39380 \
    --batch 50 \
    --status 2 \
    > "$LOGDIR/${KB}.log" 2>&1 &
  echo "started KB=$KB  PID=$!"
done

echo "LOGDIR=$LOGDIR"
```

**batch_start_parsing.sh 参数速查**:

| 参数 | 含义 | 推荐值 |
|---|---|---|
| `--kb-id` | 单 KB 限定(必填) | 从 MySQL 查 |
| `--apply` | 真跑(不带是 dry-run) | 必加 |
| `-y` | 跳过 yes 确认(后台跑必加) | 必加 |
| `--base` | ragflow API base | `http://127.0.0.1:39380`(本机) |
| `--batch` | 每批 doc 数 | **10(有用户在测试,卡顿 6~12s,基本无感)**;50(夜间空闲,卡顿 30~60s);200(吞吐高,卡顿 2~4 分钟) |
| `--status` | 候选 doc 状态 | `2` 全量重跑;默认 `0,2,4` UNSTART/CANCEL/FAIL |
| `--max-wait` | 单批最长等待秒 | 默认 7200(2h),大 doc 多调大点 |

### Step 8: 监控(扔后台前 5 分钟必看)

```bash
# 内存(关键)
free -h | head -2

# ragflow 容器内存(关键)
docker stats --no-stream | grep ragflow-qh

# GPU 利用率(看 LB 是否散开)
nvidia-smi --query-gpu=index,utilization.gpu,power.draw --format=csv,noheader

# 实时进度
tail -f $LOGDIR/*.log
```

**警戒线**:

| 指标 | 安全 | 警戒(立刻 down 切回 qh.yml) |
|---|---|---|
| `free -h` Mem used | < 350 GB | **> 400 GB** |
| `Swap used` | 0 | **任何 > 0** |
| `ragflow-qh` MEM | 40~60 GB | **> 100 GB** |
| `dmesg \| grep oom` | 无 | **有任何 kill** |

### Step 9: 扔后台过夜

确认 Step 8 监控全绿,**断开 SSH 不影响 nohup**。

可选挂个 dmesg watcher,出 OOM 自动留底:

```bash
nohup bash -c '
  while true; do
    echo "=== $(date) ==="
    dmesg -T 2>/dev/null | tail -200 | grep -iE "oom|killed|memory" | tail -3 || echo "  no oom"
    free -h | head -2
    sleep 1800
  done
' > /backup/memory_watch_$(date +%Y%m%d_%H%M%S).log 2>&1 &
```

---

## 收尾(任务跑完后)

### 1. 验证全部完成

```bash
docker exec ragflow-mysql mysql --default-character-set=utf8mb4 -uroot -pinfini_rag_flow -D rag_flow -N -B -e \
  "SELECT k.name, SUM(d.run='2') AS cancel, SUM(d.run='3') AS done, SUM(d.run='4') AS fail FROM knowledgebase k JOIN document d ON d.kb_id=k.id WHERE k.id IN ('<KB1>','<KB2>') GROUP BY k.name;" 2>/dev/null | column -t
```

期望 `cancel=0`(全跑完)或者剩很少(都是 fail 的)。

### 2. 切回默认配置

```bash
cd /data/project/ragflow/docker
docker compose -f docker-compose-qh-zy.yml down
docker compose -f docker-compose-qh.yml up -d
sleep 30
docker exec docker-ragflow-qh ps -ef | grep task_executor.py | grep -v grep | wc -l
# 默认 qh.yml: 1 个 task_executor (除非你改过)
```

### 3. 清理 fail 状态

```bash
# 看哪些 doc 跑失败了
docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -D rag_flow -e \
  "SELECT id, LEFT(name, 60) AS name, progress_msg FROM document WHERE run='4' LIMIT 20;"

# 这些通常是 deepseek-ocr2 处理不了的(手写 / 扫描质量差 / 太大),
# 后续要么换解析器, 要么人工处理
```

---

## 常见问题排查

### Q: nohup 启动后立刻退出

看日志 `cat $LOGDIR/*.log`:

- **`API 返回异常, 终止: curl: (28) timed out`** — ragflow_server 没起或者 nginx 那条路坏了。改 `--base http://127.0.0.1:39380`(直连 ragflow_server,绕过 nginx)。
- **`API 返回异常, 终止: ...401`** — Bearer token 错。看 `RAGFLOW_API_KEY` 环境变量。

### Q: GPU 只跑 1~2 张,其他闲

- 检查 `--workers` 是不是 ≥ 后端 GPU 数。`docker exec docker-ragflow-qh ps -ef | grep task_executor.py | wc -l` 看实际进程数。
- 检查 `VISION_OCR_CONCURRENCY` env 在不在容器里(`docker exec docker-ragflow-qh env | grep VISION_OCR`)。
- 检查 `pdf_parser.py` 是不是新版(`docker exec docker-ragflow-qh grep -c VISION_OCR_CONCURRENCY /ragflow/deepdoc/parser/pdf_parser.py` 应 >= 1)。

### Q: 大量 doc 跑出来是 `4 (fail)` / `0 chunks built`

- **手写 / 扫描件**:deepseek-ocr2 对手写效果差。切回 deepdoc + paddleocr,或者试 MinerU。
- **大 PDF (300+ 页)**:看是不是单 doc 解析时间超过了 `--max-wait`。调大或者拆 PDF。
- **特定 KB 全 fail**:检查 KB 的 "PDF 解析器" 配置是不是配错(`/dataset/dataset-setting/<KB_ID>` 页面)。

### Q: batch 切换瞬间 ragflow 卡 30 秒不响应

正常。`chunks` API 同步处理 N 个 doc 的 ES delete + Milvus delete + queue push,N=50 时大约 30~60 秒。`batch=200` 会涨到 2~4 分钟。

不接受的话:`--batch 20`,卡顿降到 12~24 秒。**有用户在用 / 测试时,直接 `--batch 10`,卡顿 6~12 秒,基本无感**。

> 经验值:夜间空闲跑 `--batch 50`(吞吐高);白天有用户访问 `--batch 10`(用户无感)。

### Q: 整机卡死 / SSH 进不去

参考 [优化报告](2026-05-13-parsing-throughput-optimization.html) 的事故复盘部分。**只可能在没改 swappiness 的环境上发生**。当前服务器都改过,理论上不会再发生。

如果真发生:
1. 等 5~15 分钟自愈(OOM killer 干活)
2. 不愈用 IPMI / 物理重启
3. 恢复后 swappiness 改 1 + 关 swap,**再也不会出现**

### Q: 同事的 vLLM 报 `Background loop has errored already`

是 vLLM 自身崩溃,**唯一恢复办法是重启 vLLM 服务**。让同事重启。重启之前继续跑没用,所有 OCR 请求都 500。

为避免再触发:用 `docker-compose-qh-zy.yml` 而不是跑挂的 320 路配置,128 路对 vLLM 是温和的。

---

## 速查命令清单

```bash
# 看当前 KB 状态分布
docker exec ragflow-mysql mysql --default-character-set=utf8mb4 -uroot -pinfini_rag_flow -D rag_flow -N -B -e \
  "SELECT k.name, SUM(d.run='1') AS running, SUM(d.run='2') AS cancel, SUM(d.run='3') AS done, SUM(d.run='4') AS fail FROM knowledgebase k JOIN document d ON d.kb_id=k.id WHERE k.id IN ('<KB1>','<KB2>') GROUP BY k.name;" 2>/dev/null | column -t

# 看 task_executor 心跳
docker logs --tail 100 docker-ragflow-qh | grep "reported heartbeat" | tail -5

# 看 Redis 队列长度
docker exec ragflow-redis valkey-cli -a infini_rag_flow -n 2 XLEN rag_flow_svr_queue

# 看正在被消费的 task (PEL)
docker exec ragflow-redis valkey-cli -a infini_rag_flow -n 2 XPENDING rag_flow_svr_queue rag_flow_svr_task_broker

# 看 batch_start_parsing 是否还活
ps aux | grep batch_start_parsing | grep -v grep | wc -l

# 紧急停所有解析
pkill -f batch_start_parsing.sh && \
  bash /backup/cancel_parsing_docs.sh --apply -y && \
  bash /backup/purge_parsing_queue.sh --apply -y && \
  docker restart docker-ragflow-qh
```

---

## 关键 ID 速记(fineserver 环境)

| 资源 | ID / 路径 |
|---|---|
| tenant | `f48acfd24a8711f1a407a337cd2a4040` |
| KB 图集(手写,慎跑) | `485c10aa4ad111f1b64309feed90b974` |
| KB 法律法规 | `facee27c4ad011f1b64309feed90b974` |
| KB 规范 | `3e9833be4ad111f1b64309feed90b974` |
| KB 计价研究 | `db3f32d64d0a11f1b64309feed90b974` |
| API base(本机) | `http://127.0.0.1:39380` |
| API base(外部) | `http://192.168.0.234:39080`(走 nginx,有时不稳) |
| API key | `ragflow-DnEYq5R0mwy4ecrATy7s9TuHS3grtU7cDEP9Lvy8gzY` |
| MySQL 容器 | `ragflow-mysql` |
| ES 容器 | `ragflow-es` |
| Redis 容器 | `ragflow-redis` |
| ragflow 容器 | `docker-ragflow-qh` |
| 脚本目录 | `/backup` |
| compose 目录 | `/data/project/ragflow/docker` |
| 仓库根 | `/data/project/ragflow` |

---

## 历史事故 / 修复参考

| 日期 | 事件 | 跳转 |
|---|---|---|
| 2026-05-13 | 320 路并发跑挂整机(swap 死亡螺旋) | [优化报告](2026-05-13-parsing-throughput-optimization.html) §3 |
| 2026-05-13 | vLLM Background loop errored | [优化报告](2026-05-13-parsing-throughput-optimization.html) §3.3 |
| 2026-05-13 | check_kb_team_permission 参数顺序 bug | git log `8565a90c9` 之后的 commit |
| 2026-05-13 | ES Result window too large | [优化报告](2026-05-13-parsing-throughput-optimization.html) §4.2 |
