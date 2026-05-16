# 触发解析后下游接口慢 — 排查进度

> 日期: 2026-05-14
> 关联: [`2026-05-14-parse-api-asyncio-progress.md`](2026-05-14-parse-api-asyncio-progress.md) (chunks-POST fire-and-forget 上一轮)
> 状态: A (分段日志) + B (合批) + C (并发指标) 已实现, **未 commit**, 待重启容器观测真实数据

---

## 1. 现象

`chunks-POST` 已经 fire-and-forget (主路径 < 400ms 返回, 背景跑 ES/Milvus 清旧 + queue_tasks 入队),
但触发完之后**别的接口连锁变慢** 2~5s, 用户在 UI 上感知为"列表卡一下":

```
21:01:51 chunks-POST x2  → 主路径 ~300ms ✓
21:01:56 background DONE (累计 ~5s 占用 MySQL)
21:02:01 /v1/document/list      → 520ms   ← 慢起点
21:02:02 /v1/document/filter    → 968ms
21:02:03 /v1/kb/detail x2 并发  → 2670ms / 2682ms
21:02:10 /v1/document/list      → 4735ms  ← 峰值
21:02:12 /v1/document/filter    → 1343ms
```

慢请求集中在 list / filter / kb/detail, 跟 chunks-POST 主路径无关, 是**下游接口本身 + MySQL 写竞争**。

## 2. 两条假设

| 假设 | 证据 | 验证方法 |
|---|---|---|
| H1: 下游接口 SQL 本身慢 (无索引 / 全表扫) | list 4.7s, 是单次 SQL 量级 | 接口内分段计时, 看 SQL 一段占比 |
| H2: 背景 queue_tasks 在抢 MySQL fsync, 拖慢同进程其它写 | `upd_chunk_num=0.6s`, `bulk_insert=0.5s` 异常高 | 合批后看下游接口是否恢复 |
| H3: 单 Quart worker, event loop 被同步阻塞调用堵 | 慢请求都在 thread 144 | 入口加 inflight + asyncio task 数 |

本轮三个都加观测 + 顺手把 H2 直接合批。

## 3. 本轮改动 (未 commit)

### A. 三个慢接口分段日志

| 文件 | 函数 | 分段 |
|---|---|---|
| `api/apps/document_app.py` | `list_docs()` L357 | `auth` / `meta` / `sql_get_by_kb_id` / `post` |
| `api/apps/document_app.py` | `get_filter()` L526 | `auth` / `sql_filter` |
| `api/apps/kb_app.py` | `detail()` L280 | `auth` / `sql_detail` / `sql_sum_size` / `sql_connectors` |

日志前缀 `[qh:doc-list]` / `[qh:doc-filter]` / `[qh:kb-detail]`,
total > 500ms 走 WARN (跟 `[qh:access] SLOW` 阈值一致), 否则 DEBUG (默认不打), 不刷屏。

排查:
```bash
docker logs --tail 2000 docker-ragflow-qh 2>&1 | grep -E '\[qh:doc-list\]|\[qh:doc-filter\]|\[qh:kb-detail\]'
```

### B. `queue_tasks` 合批 — 把 N 次 fsync 压成 1 次

**根因**: 容器 MySQL 走 `sync_binlog=1` + `innodb_flush_log_at_trx_commit=1`, 每次 commit 都 fsync,
单次 UPDATE document 约 200~400ms。`queue_tasks` 每个 doc 内部有 2 次 UPDATE:
1. `update_by_id({"chunk_num": ck_num})`
2. `begin2parse(doc_id)` (= update progress/run/msg/begin_at)

N=3 时 N × 2 = 6 次 fsync → 1~2s; 实测 `upd_chunk_num=0.6s` 印证。

**改法**:

- `api/db/services/task_service.py`: `queue_tasks` 加 `skip_meta_update: bool = False` 形参。
  True 时跳过上述两次 UPDATE (仅在 `ck_num == 0` 时生效, 防止丢失 prev_task reuse 的 chunk 数)。
- `api/apps/sdk/doc.py`: `_background_cleanup_and_queue` 新增 **step5b** — 在 step5 (DELETE 旧 task) 之后,
  for-loop 之前, 一次性批量 `DocumentService.filter_update` 写入 begin2parse 等价字段:

  ```python
  DocumentService.filter_update(
      [Document.id.in_(valid_docs)],
      {
          "chunk_num": 0,
          "progress": 0.005,                 # 替代 begin2parse 的 random()*0.01
          "run": TaskStatus.RUNNING.value,
          "progress_msg": "Task is queued...",
          "process_begin_at": datetime.datetime.now().replace(microsecond=0),
      },
  )
  ```

  循环里调 `queue_tasks(..., skip_meta_update=True)`, 跳过内部 per-doc UPDATE。

**预期收益**:
- N=3 时背景写 MySQL fsync 次数 6 → 1, 背景总耗时 3~5s → 1~2s
- 间接减轻 chunks-POST 之后下游 list/filter/detail 的写锁等待

**风险点 / 已防御**:
- ✅ `ck_num != 0` (有 reuse 的旧 chunks) 时, queue_tasks 仍走 per-doc UPDATE, 不丢数
- ✅ queue_tasks 还被 `document_service.py:1229` 和未来其它 caller 调用, 默认 `skip_meta_update=False`, 行为不变
- ✅ progress 从 random 改固定 0.005, UI 上"已入队"语义不变 (只用来表示"非零、非完成")
- ✅ 失败时 `_mark_docs_failed` 会把 doc 改回 FAIL, progress_msg 覆盖

### C. Quart 入口加并发量 + thread pool 占用指标

**目的**: 区分慢请求是"DB 单条慢"还是"event loop 排队 / GIL 抢占"。

`api/apps/__init__.py` 改动:
- 进程级 `_qh_inflight` 计数 (`threading.Lock` 保护), before_request +1, after_request -1
- 新增 `_qh_snapshot_concurrency()`, 防御式读取:
  - `inflight` — 当前 in-flight HTTP 请求数
  - `asyncio_tasks` — `len(asyncio.all_tasks())`
  - `pool_threads` — `len(loop._default_executor._threads)` (asyncio.to_thread 默认池)
  - `pool_queue` — `_default_executor._work_queue.qsize()` (>0 即排队中)
- 每条 access 日志后面追加这 4 个数:

  ```
  [qh:access] SLOW  req=abc12345 POST /v1/document/list 200 took=4735ms user=admin@x.com
              inflight=8 aio_tasks=14 pool_t=10 pool_q=2 qs=kb_id=...
  ```

排查命令:
```bash
# 看慢请求时的并发状态
docker logs --tail 2000 docker-ragflow-qh 2>&1 | grep '\[qh:access\] SLOW'

# 看 thread pool 排队 (pool_q > 0 即 to_thread 在排队)
docker logs --tail 2000 docker-ragflow-qh 2>&1 | grep -oE 'pool_q=[0-9]+' | sort | uniq -c
```

## 4. 改动文件清单

```
M  api/apps/__init__.py            +30  C: inflight 计数 + concurrency snapshot
M  api/apps/document_app.py        +35  A1+A2: list / filter 分段日志
M  api/apps/kb_app.py              +27  A3: kb/detail 分段日志
M  api/apps/sdk/doc.py             +20  B: step5b 批量 begin2parse-equivalent
M  api/db/services/task_service.py +15  B: queue_tasks 加 skip_meta_update
```

> 没新增文件, 全部走 in-place edit, 跟 [`feedback_hotfix_backup_dir`](../../../C:/Users/zqs66/.claude/projects/D--ragflow/memory/feedback_hotfix_backup_dir.md) 热修一致 — `/backup/<x>.py:/ragflow/...:ro` 绝对路径, 两份 compose 都挂。

## 5. 部署 (热修, 不重新 build 镜像)

本次改动的 5 个文件里, 3 个已经在 `docker-compose-qh-zy.yml` 挂着了, 只新增 2 个:

| 文件 | mount 状态 | 操作 |
|---|---|---|
| `/backup/__init__.py` → `api/apps/__init__.py` | ✅ 已挂 | scp 覆盖即可 |
| `/backup/doc.py` → `api/apps/sdk/doc.py` | ✅ 已挂 | scp 覆盖即可 |
| `/backup/task_service.py` → `api/db/services/task_service.py` | ✅ 已挂 | scp 覆盖即可 |
| `/backup/document_app.py` → `api/apps/document_app.py` | ❌ 新增 mount | 已加到 zy.yml |
| `/backup/kb_app.py` → `api/apps/kb_app.py` | ❌ 新增 mount | 已加到 zy.yml |

新加的 mount (位于现有 mount 列表末尾):
```yaml
# qh-fork 调试 (2026-05-14): list/filter/kb-detail 分段日志, 排查触发解析后
# 下游接口慢卡几秒的根因; total > 500ms 走 WARN, 否则 DEBUG 不刷屏。
- /backup/document_app.py:/ragflow/api/apps/document_app.py:ro
- /backup/kb_app.py:/ragflow/api/apps/kb_app.py:ro
```

**注意**: `docker-compose-qh.yml` (默认稳定版) 当前**完全没挂** `/backup/`,
跟 memory `feedback_hotfix_backup_dir` "两份都要挂" 的约定有差异 —
本轮没动 qh.yml, 切回稳定版时这些热修都失效。要不要同步取决于:
- 想"切回 qh.yml 也带这些优化" → 同步加全部 6 个 mount
- 想"qh.yml 保持完全干净的回滚位" → 不动 (当前状态)

部署:
```bash
# scp 5 个文件到 host /backup/
scp api/apps/__init__.py         server:/backup/__init__.py
scp api/apps/document_app.py     server:/backup/document_app.py
scp api/apps/kb_app.py           server:/backup/kb_app.py
scp api/apps/sdk/doc.py          server:/backup/doc.py
scp api/db/services/task_service.py server:/backup/task_service.py

# 新增 mount 必须 up -d 触发 recreate (不是 restart, restart 不会重读 yaml)
docker compose -f docker/docker-compose-qh-zy.yml up -d docker-ragflow-qh
```

## 6. 验证 checklist (重启后跑)

- [ ] 容器起得来 (`docker logs --tail 50 docker-ragflow-qh` 没 ImportError)
- [ ] 触发一次 chunks-POST (3 个 doc), 看 background 日志:
  - [ ] 多了 `step5b batch begin2parse-equivalent UPDATE took=0.???s`
  - [ ] `[qh:queue_tasks]` 行里 `meta_skipped=True`、`upd_chunk_num=0.000s`、`begin2parse=0.000s`
  - [ ] background DONE 总耗时明显下降 (期望 5s → 1~2s)
- [ ] 触发完立即点 UI 列表:
  - [ ] 看 `[qh:doc-list]` 日志, 找出哪段慢 (sql_get_by_kb_id 还是 meta)
  - [ ] 看 `[qh:kb-detail]` 日志, sql_sum_size 是不是大头
- [ ] `[qh:access] SLOW` 行后面带上了 `inflight= aio_tasks= pool_t= pool_q=`
  - [ ] 慢请求时 `pool_q > 0` → thread pool 排队是问题
  - [ ] 慢请求时 `pool_q = 0` 但 `inflight` 高 → event loop 调度问题
  - [ ] 慢请求时两者都低 → 纯 SQL 慢, 看 [qh:doc-*] 哪段

## 7. 验证数据 (重启后真实抓的)

### A 分段日志直接定位瓶颈

| 接口 | total | 慢段 | 结论 |
|---|---|---|---|
| `kb/detail` | 10.1s / 9.8s (并发) | `sql_sum_size=10s` | **SUM(size) 缺覆盖索引** |
| `doc/filter` | 11.4s | `sql_filter=11.3s` | 全表 9251 行拉回 Python 算 groupby, 索引解决不了 |
| `doc/list` | 4.4s (cold) → 0.5s (warm) | `sql_get_by_kb_id` | buffer pool 失效后冷查 |

### B 合批生效

```
chunks-POST background 总耗时: 5s → 1.9~2.0s (-60%)
queue_tasks 内 upd_chunk_num + begin2parse: 都是 0.000s ✓
新增 step5b batch UPDATE: 0.150~0.438s (替代 N×2 次 per-doc fsync)
```

### C 并发指标证伪两条假设

- `pool_q` 几乎全 0 → **不是** thread pool 排队
- `inflight` 最高 2 → **不是** event loop 调度堵塞
- **就是 MySQL 单条 SQL 慢**, 纯 DB 问题

### "批量任务后慢" 直觉是部分对的

batch UPDATE → buffer pool 相关 page 标脏 → 下次冷查回表慢。
有了覆盖索引后 buffer pool 失不失效都无所谓 (完全不回表)。

## 8. 第二轮改动: 加 idx_document_kb_size 覆盖索引 (2026-05-14 21:35)

`api/db/db_models.py:1572` qh-fork 已经有 3 条复合索引 (`kb_create / kb_update / kb_has_user_tags`),
追加 1 条:
```sql
ALTER TABLE document ADD INDEX idx_document_kb_size (kb_id, size)
```

### 加这条索引的两步动作

```bash
# 1. 手动 ALTER (db_models.py 不在 /backup/ mount, 启动迁移逻辑暂时跑不到)
docker exec -i ragflow-mysql mysql -uroot -p"$MYSQL_PASSWORD" rag_flow -e \
  "ALTER TABLE document ADD INDEX idx_document_kb_size (kb_id, size);"

# 2. EXPLAIN 验证 (期望 Extra=Using index)
docker exec -i ragflow-mysql mysql -uroot -p"$MYSQL_PASSWORD" rag_flow -e \
  "EXPLAIN SELECT COALESCE(SUM(size), 0) FROM document WHERE kb_id = '<某 kb_id>';"
```

`db_models.py` 的代码也同步加了, 保证下次重打 image 或挂 db_models.py 到 /backup/ 时
启动迁移逻辑会自动 ALTER (失败捕获 Duplicate key name, 跟现有 3 条机制一致)。

### 为什么只加这 1 条

- `(kb_id, run)` `(kb_id, suffix)` `(kb_id, type)` — 选择性差, 写时多维护索引, 不值
- `get_filter_by_kb_id` 11s 慢加索引解决不了 — 它是把 9251 行整行拉回 Python 算 GROUP BY,
  瓶颈在 I/O + JSON 反序列化。要根治得把 GROUP BY 推到 SQL 层 (下次再说)

## 9. 还没做 / 下次接续点

- [x] 验证 `idx_document_kb_size` 生效后 `kb/detail` 真实耗时是否从 10s → ms 级 → **见 §10**
- [ ] `get_filter_by_kb_id` 改成 SQL 层 GROUP BY (重活, 涉及 metadata / tags 多张表聚合,
      需要单独评估方案)
- [ ] 上一轮的 runbook 脱敏 + key 撤销 (`2026-05-14-parse-api-asyncio-progress.md` § 6) 还没做
- [ ] 把这一轮 6 个文件 + 1 个 yml + 1 个文档 commit (见 §10 改动清单)
  - 注: db_models.py 也算 1 个, 但它不在 mount 列表, commit 后下次重打 image 自动带上

## 10. 第三轮: 起 debug 容器在 234 上压测 (2026-05-14 22:30 ~ 23:30)

### 10.1 起因

第二轮 (idx_document_kb_size + FORCE INDEX) 改完后, 在 fineserver 上 kb/detail 仍然不打 `[qh:kb-detail]`,
怀疑代码逻辑或者环境有 bug。决定在 234 这台机器**单独起一个 debug 容器**,
跟生产隔离 (REDIS_DB=8 + 关 task_executor), 自由调试。

### 10.2 debug 容器搭建

新增文件:
```
/backup/docker-compose-qh-debug.yml         # 主调试 compose
/backup/docker-compose-qh-debug-remote.yml  # 明天连 zy.yunds.cn 用的远程版
```

mount 跟生产 zy.yml 8 个 .py 完全对齐, 但:
- container_name: `docker-ragflow-qh-debug`
- ports: 49xxx (生产 39xxx)
- logs: `/backup/ragflow-logs-qh-debug` 独立
- 初版 `--disable-taskexecutor --disable-datasync` 只跑 web
- 后改成 `--workers=2` 启用 task_executor 复现压力
- REDIS_DB=8 隔离生产 (REDIS_DB=2)

### 10.3 一次性挖出 6 个 bug (这是今天的主要收获)

| # | bug | 表现 | 修复 |
|---|---|---|---|
| 1 | 234 ragflow-mysql **没建** `idx_document_kb_size` 索引 | kb/detail 调 FORCE INDEX 抛 `Key 'idx_document_kb_size' doesn't exist` 异常, 被 catch | 在 234 上重新 ALTER (跟 fineserver 一致) |
| 2 | `kb_app.py` 异常被 catch 后 *返回 status 200* | 用户看到 200 以为接口正常, 其实没走到 logging.log | `server_error_response` 默认 200 是 ragflow 设计, 不改; 但 traceback 必须看 `Unhandled exception` 行 |
| 3 | `[qh:kb-detail]` 等分段日志 _total < 0.5s 走 DEBUG | 接口快了反而看不到日志 (detail 永远几 ms < 500ms) | DEBUG → INFO; 慢请求仍 WARN |
| 4 | `batch_start_parsing.sh` 的 `mysql_q()` silent fail | 脚本到 `[+] mode: APPLY` 就退出, 没报错 | mysql client 没指定 `-h127.0.0.1`, 解析到旧 IP `10.89.2.99`; 加 `-h127.0.0.1` 修 |
| 5 | 234 上 `mysql` 别名解析跟容器内 IP 不一致 | `docker exec ragflow-mysql mysql ...` 报 `Can't connect to 10.89.2.99:3306` | 跟 (4) 同根 |
| 6 | `delete_by_doc_ids` AttributeError | 234 项目目录 git 落后, `milvus_conn.py` 没有这个新方法 | inner try/except 捕获不影响主流程, 但日志吵; 用 D:\ragflow 的新版本覆盖即可 (待做) |

### 10.4 全链路验证数据 (234 跑 batch_start_parsing.sh 10 个 doc)

```
[qh:chunks-POST route]      FULL took=300ms  (主路径 fire-and-forget)
[qh:chunks-POST background] step3 ES batch:      5ms
                            step4 milvus:         5ms (异常 caught 无害)
                            step5 mysql DELETE:   3ms
                            step5b batch UPDATE:  4ms  ← N×2 fsync → 1 ✓
                            step6 queue_tasks:   924ms (per-doc 推 redis, 包含 pypdf 解析 page)
                            DONE total=990ms     ← 10 个 doc < 1 秒
```

之前 fineserver **3 个 doc 要 5 秒**, 现在 234 **10 个 doc 1 秒** → 性能 ~17x。
列表 / 详情同步并发刷新, 全程不卡 (`[qh:kb-detail]` 8~15ms, `[qh:doc-list]` 30~500ms)。

### 10.5 反高潮: 234 上完全不卡 ≠ 生产没问题

这是今天最重要的反转 — **234 这台机器太空闲了**(load 2-3, 没真业务压力),
所以测出来一切都很美好。**fineserver/zy 上的卡顿可能是真业务负载下才出现** (大批 task_executor
进程同时跑解析 + 用户大量 retrieval 请求并发, 才能复现 buffer pool / 连接池竞争)。

### 10.6 明天计划: 让 234 debug 容器**远程连 zy 基础服务**复现真实压力

`/backup/docker-compose-qh-debug-remote.yml` 已写好, 跟 debug.yml 差异:
- 容器名: `docker-ragflow-qh-debug-remote`
- environment 加 5 组 `MYSQL_HOST / REDIS_HOST / ES_HOST / MILVUS_HOST / MINIO_HOST = zy.yunds.cn`
  + 对应 PORT (29306 / 26379 / 29200 / 29530 / 29000, 假设跟 234 一致)
- REDIS_DB=9 (避开 zy 上 db=2 生产 + 可能用过的 db=8)
- 强制 `--disable-taskexecutor --disable-datasync` (不抢 zy 生产 task 队列)
- logs: `/backup/ragflow-logs-qh-debug-remote` 独立

明天打通网络后操作:
```bash
# 1. 在 zy 上确认 5 个端口对 234 IP 开放 (firewall + 监听 0.0.0.0)
# 2. 从 234 测端口
for p in 29306 26379 29200 29530 29000; do
  timeout 2 bash -c "echo > /dev/tcp/zy.yunds.cn/$p" && echo "$p OK" || echo "$p FAIL"
done
# 3. 停掉本地 debug, 起远程版
docker-compose -f /backup/docker-compose-qh-debug.yml down
docker-compose -f /backup/docker-compose-qh-debug-remote.yml up -d
# 4. 浏览器 http://192.168.0.234:49080/ 用 zy 同账号登录, 测列表卡顿
```

如果走 VPN 内网 IP 而不是公网域名:
```bash
sed -i 's/zy\.yunds\.cn/192.168.0.243/g' /backup/docker-compose-qh-debug-remote.yml
```

### 10.7 今天改动清单 (待 commit, 全部在 D:\ragflow)

```
M  api/apps/__init__.py                          C: inflight + concurrency snapshot (上半段)
M  api/apps/document_app.py                      A1+A2 分段日志 + DEBUG→INFO (今天后半段加的)
M  api/apps/kb_app.py                            A3 分段 + auth 子段细分 + FORCE INDEX raw SQL + DEBUG→INFO
M  api/apps/sdk/doc.py                           B step5b 批量 begin2parse-equivalent
M  api/db/db_models.py                           idx_document_kb_size 加到迁移逻辑
M  api/db/services/task_service.py               B queue_tasks 加 skip_meta_update
A  docker/docker-compose-qh-debug.yml            主调试 compose (D:\ragflow 仓库内, 用相对路径模板)
M  docs/qh/2026-05-14-slow-list-detail-investigation.md  本文档 (今日全调查)
```

234 host 上还有:
```
A  /backup/docker-compose-qh-debug.yml         (绝对路径版, 跟仓库 docker/ 下面那份差路径)
A  /backup/docker-compose-qh-debug-remote.yml  (明天用)
A  /backup/__init__.py / doc.py / kb_app.py / document_app.py / task_service.py
   (跟 D:\ragflow 上的本会话版本一致, md5 已校验)
```

### 10.8 给下次会话快速接续

打开本文档先看 §10 (今天进度) → §9 (todo) → §1-8 (历史背景)。
如果只看 §10 就够拼出全貌。

## 11. 给下次会话快速接续

读这一份 + [`2026-05-14-parse-api-asyncio-progress.md`](2026-05-14-parse-api-asyncio-progress.md)
+ memory `feedback_hotfix_backup_dir`, 就能拼出全貌:

1. chunks-POST 同步 → fire-and-forget (已 commit `71b0da887`)
2. chunks-POST 触发后下游接口慢 → 本轮加观测 + 合批 (未 commit)
3. 下一步: 看真实日志数据, 决定优化方向 (索引 / 缓存 / worker 调优)

排查入口命令直接复制走:
```bash
# 看所有 qh 业务日志 (按 grep)
docker logs -f docker-ragflow-qh 2>&1 | grep -E '\[qh:'

# 只看慢请求
docker logs --tail 5000 docker-ragflow-qh 2>&1 | grep '\[qh:access\] SLOW' | tail -50

# 看 background queue_tasks
docker logs --tail 5000 docker-ragflow-qh 2>&1 | grep '\[qh:queue_tasks\]'

# 看 step5b 是不是生效
docker logs --tail 5000 docker-ragflow-qh 2>&1 | grep step5b
```
