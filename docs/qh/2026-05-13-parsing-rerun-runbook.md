# 解析任务重跑 Runbook

> 最后更新:2026-05-14
> 场景:全量 / 部分 KB 重新解析(向量维度切换、embedding 模型变更、批量失败重跑)
>
> 配合阅读:
> - [2026-05-13-parsing-throughput-optimization.html](2026-05-13-parsing-throughput-optimization.html) — 优化原理与事故复盘
> - [2026-05-14-parse-api-asyncio-progress.md](2026-05-14-parse-api-asyncio-progress.md) — chunks-POST 异步化 + 批量删进度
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
  --header "Authorization: Bearer $RAGFLOW_API_KEY" \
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
# API key 从 ragflow UI > 团队设置 > API key 处生成, 不要硬编码到任何文件
export RAGFLOW_API_KEY=<填入实际的 ragflow API key>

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

## 性能排查 (2026-05-14 调试中)

> **背景**:线上 234 跑 `batch_start_parsing.sh` 期间,即使 `--batch 2`(发了两个 doc)
> `POST /api/v1/datasets/<id>/chunks` 接口仍要 **3.68s**(参考日志 `16:59:54 ... 5591ms`)。
> 期望 batch=2 是亚秒级。已经做了 `_parse_documents_sync` 线程化 + ES/Milvus 批量删
> (commit `71b0da887`),线程化堵不住事件循环这一步是确定的,**剩下的 3s+ 必有别的瓶颈**。
>
> 怀疑路径(待排除):
> 1. **MySQL 连接池被 task_executor 抢光** — 8 worker × N task each × 频繁 `update_progress` →
>    pool 不够 → ragflow_server 的 `DocumentService.query` / `update_by_id` / `get_by_id` 排队等连接,
>    能解释 step1 validate / step2 update / step6 get_by_id 任意一段为啥比预期慢。
> 2. **Milvus `delete_by_doc_ids` 扫所有 tenant collection** — 即使 doc_ids 只有 2 个,
>    expr 是 `doc_id in [...]`,Milvus 内部还是要全 collection 扫一遍,可能慢。
> 3. **ES `delete_by_query` refresh** — `terms` filter 命中 0 条时也要等 refresh 才返回。
> 4. **route 阶段** `accessible()` / `get_request_json()` / `check_duplicate_ids` 任一段慢。

### 调试方案对比

| 路径 | 方案 | 选用 | 原因 |
|---|---|---|---|
| **A** | **请求级别打点日志**(在 `_parse_documents_sync` 每段加 `time.monotonic()` + `logging.info`) | ✅ **强烈推荐** | 改动小、零风险、关联性最直接(每条慢请求自带分段耗时);线上拿日志即可定位 |
| B | 实时 sampling probe(`scripts/probe_chunks.sh` 1Hz 采 MySQL/ES/Milvus/OS/容器) | 辅助 | 关联慢请求时刻的系统状态(连接数、长查、loadavg);不能告诉你慢在 chunks 内部哪一段 |
| C | py-spy / pyflame on ragflow_server | 不用 | 重 / 需进容器 / 怕拖累线上 |
| D | MySQL slow_log + ES slow log | 不用 | 改 my.cnf 要重启 / ES 要逐 index 配,改动太大 |

> **结论**:**A + B 组合**。A 出主因,B 出旁证。先看 A 的日志,如果某一段(如 step1 / step6)
> 一直 > 500ms,再叠 B 的 MySQL 连接 / ES tp / Milvus health 时间线对齐看是不是外因。

### 路径 A:已写完的代码 (✅)

`api/apps/sdk/doc.py` 已完成插桩,涵盖 chunks-POST 全链路 8 个时间点,见 `_parse_documents_sync`
和 `parse` route。每条请求会打:

```
[chunks-POST route] accessible() check took=0.002s
[chunks-POST route] parse req + dedup took=0.001s n=2
[chunks-POST] enter sync worker n_in=2 ds=<id> tenant=<id>
[chunks-POST] step1 validate took=0.xxxs n_valid=2 n_notfound=0
[chunks-POST] step2 mysql update_by_id (n=2) took=0.xxxs
[chunks-POST] step3 es delete_by_query (batch) took=0.xxxs
[chunks-POST] step4 milvus delete_by_doc_ids (batch) took=0.xxxs
[chunks-POST] step5 mysql DELETE task (batch) took=0.xxxs
[chunks-POST] step6 get_by_id + storage_addr + queue_tasks (per-doc, n=2) took=0.xxxs
[chunks-POST] DONE total=X.XXXs n=2
[chunks-POST route] FULL took=X.XXXs ds=<id>
```

判读规则:
- 单段 < 50ms = 正常;
- 单段 > 500ms = **可疑,记下时间戳和 step 号**;
- `route FULL` - `DONE total` 差值大 = 线程切换 / GIL 排队问题(目前没见过)。

### 路径 A:部署 (still TODO,今晚做)

代码在仓库 `api/apps/sdk/doc.py`。两种部署方式选一:

```bash
# 方式 A1: 用 git pull + recreate (干净,推荐)
cd /data/project/ragflow
git pull   # 拉到最新 main_qh,带 71b0da887 + 本次插桩
cd docker
docker compose -f docker-compose-qh-zy.yml up -d   # recreate 触发新代码加载

# 方式 A2: 走 /backup/ 热修 (compose 里已 mount /backup/doc.py:/ragflow/api/apps/sdk/doc.py:ro)
# 把仓库的 api/apps/sdk/doc.py 直接 cp 到服务器 /backup/doc.py 然后 up -d 触发 recreate
scp api/apps/sdk/doc.py root@fineserver:/backup/doc.py
ssh root@fineserver "cd /data/project/ragflow/docker && docker compose -f docker-compose-qh-zy.yml up -d"
```

> 注意:Python 进程不热重载,改完 `/backup/doc.py` 必须 `up -d` 触发 recreate 才生效
> (compose 里 `container_name: docker-ragflow-qh` 单实例)。

### 路径 A:验证 + 取证

```bash
# 触发一次 batch=2 的 chunks-POST
curl -X POST "http://127.0.0.1:39380/api/v1/datasets/<KB_ID>/chunks" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"document_ids": ["<doc1>", "<doc2>"]}' \
  -w "\nHTTP=%{http_code} time_total=%{time_total}s\n"

# 立刻拉日志 (容器内日志 -> stdout, 走 docker logs)
docker logs --tail 200 docker-ragflow-qh 2>&1 | grep -E '\[chunks-POST'

# 期望全段 < 50ms,total < 200ms。如果 total > 1s,记下哪一段 > 500ms。
```

### 路径 B:辅助 probe (`scripts/probe_chunks.sh`)

只读采样,1Hz 写 `/tmp/probe_<时间戳>.log`,完全不动 ragflow 服务,有 30 分钟自动停的安全阀。

```bash
# 上传到服务器
scp scripts/probe_chunks.sh root@fineserver:/backup/probe_chunks.sh
ssh root@fineserver chmod +x /backup/probe_chunks.sh

# 后台跑,触发慢请求,关联时间戳
ssh root@fineserver
/backup/probe_chunks.sh &
sleep 2
# 然后触发 chunks-POST,记下时间戳
# 看那一刻 mysql conn / es-tp / loadavg 有没有异常
grep '17:30:' /tmp/probe_*.log
kill %1
```

采集维度:MySQL `Threads_connected/running/Max_used/Slow_queries` + 长查询 SQL、
ES cluster health + 异常 thread pool、Milvus `/healthz`、OS `loadavg + vmstat`、
容器内 ragflow_server 线程/fd 数、容器内 TCP established 到 mysql/es/milvus/redis 各几条。

### 今晚下一步 (TODO)

- [ ] 把当前 `api/apps/sdk/doc.py` 推到 234 服务器(走 git pull 或 /backup 热修);
- [ ] `up -d` 触发容器 recreate,验证日志确实出现 `[chunks-POST` 行;
- [ ] 单独触发 batch=2 chunks-POST,grep 拿一条完整日志记入本文档;
- [ ] 如果 step1/step2/step6 任一段 > 500ms,叠加 probe.sh 看 MySQL 连接池是不是耗尽;
- [ ] 如果 step4 milvus > 500ms,看是不是 collection 数太多 / expr 太长 → 评估改成 per-collection 异步并发;
- [ ] 把根因 + 修法补到本节"已定位的瓶颈"小表(明天补)。

### 已定位的瓶颈 (2026-05-14 17:47 首批日志)

实测样本:`POST /api/v1/datasets/3e98.../chunks` body 2 个 doc(16MB / 6MB PDF),
`time_total=2.820s`、`DONE total=2.819s`(线程化路径本身只占 ~1ms,事件循环没堵)。

```
step1 validate                                  0.002s   ✅
step2 mysql update_by_id (n=2)                  0.402s   ⚠️ 200ms/doc
step3 es delete_by_query (batch)                0.098s   ✅
step4 milvus delete_by_doc_ids (batch)          0.321s   ⚠️
step5 mysql DELETE task (batch)                 0.089s   ✅
step6 get_by_id + storage_addr + queue_tasks    1.904s   ❌ 大头, 950ms/doc
DONE total                                      2.819s
```

| 段 | 实测耗时 | 根因 | 修法候选 |
|---|---|---|---|
| **step6** | 1.904s (67%) | `queue_tasks` 在请求路径上做了 ① MinIO 下载整个 PDF (`STORAGE_IMPL.get`),② `PdfParser.total_page_number` 用 PyMuPDF open 整个文件,只为切 12 页/task 的区间。16MB PDF 在内网 MinIO 约 200~400ms,PyMuPDF open 100+ 页约 300~500ms,合计 ~950ms/doc 对得上。见 `api/db/services/task_service.py:393-413` | **方案 1(架构)**: 切 task 区间推迟到 task_executor (它本来就要拉文件), chunks-POST 只在 MySQL 插一条占位 task `from_page=0, to_page=10^9`,executor 拿到再 `total_page_number` + 切片 + 重排队。改动面中等,但是真正的根治。**方案 2(并发)**: `queue_tasks` per-doc 用 `concurrent.futures.ThreadPoolExecutor` 并发,N=50 时 950ms × 50 → 950ms × ⌈50/8⌉ ≈ 6s,比同步 47s 好看,但仍然占着 ragflow_server 内 N 路 MinIO + PyMuPDF I/O。**方案 3(轻量)**: 只去掉 PyMuPDF 那次 open,用 PDF trailer 里的 `/Pages/Count` 直接读(纯 bytes 操作,~10ms),保留 MinIO 下载 — 节流 ~50%。 |
| **step2** | 0.402s (14%) | `DocumentService.update_by_id` per-doc 一次 MySQL UPDATE,200ms/doc 远高于正常的 5~10ms。怀疑 task_executor 8 worker 频繁 `update_progress` 抢光了 peewee 连接池(默认 max=8),ragflow_server 排队等连接。需要 probe.sh 关联 `Threads_connected` / `Max_used_connections` 验证。 | 改成单条 `UPDATE document SET ... WHERE id IN (...)` 一次 round-trip(走 `DocumentService.update_many_by_id` 或裸 SQL)。如果连接池真的耗尽,顺手把 `MaxConnectionsPool` 调到 32+。 |
| **step4** | 0.321s (11%) | `delete_by_doc_ids` 已批量,但内部对 tenant 名下**每个 collection** 都要执行一次 `delete + flush`,collection 多时被放大。 | 短期:接受。中期:看 `common/doc_store/milvus_conn.py` 里 `delete_by_doc_ids` 是不是能用 partition_key 缩到单 collection,或者把 flush 异步化。 |

**线程化结论已验证**:`route FULL` - `DONE total` = 1ms,asyncio.to_thread 几乎零开销,事件循环期间能正常服务其它请求(日志里穿插的 `/v1/document/list` 200 ms 范围也响应正常)。这一层 `71b0da887` 的改动达成预期,**接下来的优化在 `queue_tasks` 内部**。

### 下一步决策点

请挑一个方向,定了我再动代码:

- **A. 方案 3(轻量)** — 改 `total_page_number` 用 PDF trailer 直接读页数,不开 PyMuPDF。期望 step6 → ~1.0s,total → ~1.9s。**最小改动,最快出活,今晚就能上**。
- **B. 方案 2(并发)** — `queue_tasks` per-doc 走线程池(8 路)。期望 step6 → ~250ms,total → ~1.1s。改动小,但批量大时仍会吃 MinIO 带宽 + 容器内存。
- **C. 方案 1(架构,根治)** — 切 task 推迟到 executor。期望 step6 → ~10ms(只 MySQL insert + Redis push),total → ~700ms。改动大,要碰 `queue_tasks` + executor `handle_task` 两边,新增一种 "uninitialized task" 状态。
- **D. 先改 step2(连接池)** — 顺手拿低垂果实。改完再回头看 step6。
- **E. 都不改, 先开 probe.sh 取证** — 把 step2 的 MySQL 连接池 / step4 的 Milvus collection 数确认了再选方向。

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
| API key | 从 ragflow UI > 团队设置 > API key 处生成, 注入 `RAGFLOW_API_KEY` 环境变量 |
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
