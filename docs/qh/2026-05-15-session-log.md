# 2026-05-15 排查会话总进度 — 接续测试用

> **最后更新**: 2026-05-16(§8 续:fineserver OCR 整机宕机 + 项目大瘦身)
>
> 关联:
>   - [`2026-05-14-slow-list-detail-investigation.md`](2026-05-14-slow-list-detail-investigation.md) §10 (前一天的代码层调研)
>   - [`2026-05-15-mysql-tuning.md`](2026-05-15-mysql-tuning.md) (MySQL 配置调优, 因迁 SSD 后没必要做了, 保留备用)
>   - [`2026-05-15-data-to-ssd-migration.md`](2026-05-15-data-to-ssd-migration.md) (SSD 迁移记录)
>   - [`2026-05-16-deepseek-ocr2-fineserver-outage.html`](2026-05-16-deepseek-ocr2-fineserver-outage.html) (5-16 fineserver 事故报告 HTML)

---

## 1. 一句话总结

zy 39080 列表卡顿 (4-5s) 的**所有真凶今天都挖到并修了**:
- **磁盘 HDD fsync 慢** → 同事帮迁数据库到 NVMe SSD
- **MySQL plan 错误 (LEFT JOIN user_canvas 触发 hash join)** → 拆两步查询
- **ES N+1 (doc-list 每次拉整个 KB metadata)** → 把 doc_id 推到 ES condition
- **前端 detail 重复调用 + tags 千项卡死** → React Query dedup + top 50 截断 + 自由输入

234 debug-remote 验证全套优化: **列表/详情接口 4.5s → 1-1.5s, chunks-POST 主路径 < 400ms, init_llm_factory 200s → 29s**。

zy 39080 **还没合代码**, 用户决定测完前后端再统一推。

---

## 2. 今天做完的所有改动 (按时间顺序)

### 2.1 Backend Python 改动 (D:\ragflow 仓库内已改)

| 文件 | 改动 | 部署到 234 debug-remote |
|---|---|---|
| `api/db/services/document_service.py` | `get_by_kb_id` 拆两步查询 (step1 SELECT id 走 idx_document_kb_create, step2 用 IN 拉完整 JOIN); `get_filter_by_kb_id` 删 JOIN + 单 SQL + 不拉 ext_json LONGTEXT 用 CASE WHEN | ✓ ro-mount |
| `api/db/services/doc_metadata_service.py` | `get_metadata_for_documents` 把 doc_ids 推到 ES condition (避免 14000 行 metadata 全表扫) | ✓ ro-mount |
| `api/apps/document_app.py` | `[qh:doc-list/filter]` 慢路径加 DIAG: ping_ms / n_trx / trx_top / bg_inflight | ✓ ro-mount |
| `deepdoc/parser/pdf_parser.py` | `_process_one` OCR 重试 3 次 (退避 1s/2s); 失败 page 累计并 callback `WARN OCR failed N/M pages` 写进 progress_msg | ✓ ro-mount |
| `common/doc_store/milvus_conn.py` | (前一天就有的) `delete_by_doc_ids` 方法; 推到 234 修复昨天 §10.3 #6 AttributeError | ✓ ro-mount |
| `api/db/services/task_service.py` | (前一天就有的) `queue_tasks` 加 skip_meta_update 跳 per-doc 2 次 UPDATE | ✓ ro-mount |
| `api/apps/sdk/doc.py` | (前一天就有的) chunks-POST step5b batch UPDATE document 合批 | ✓ ro-mount |
| `api/apps/__init__.py` | (前一天就有的) inflight + concurrency snapshot | ✓ ro-mount |
| `api/apps/kb_app.py` | (前一天就有的) kb-detail 分段 + FORCE INDEX | ✓ ro-mount |
| `api/apps/restful_apis/milvus_sync_api.py` | (前一天就有的) | ✓ ro-mount |

### 2.2 Frontend TS 改动 (D:\ragflow 仓库内已改)

| 文件 | 改动 |
|---|---|
| `web/src/hooks/use-knowledge-request.ts` | `useFetchKnowledgeBaseConfiguration`: queryKey 加 knowledgeBaseId; staleTime=5000 + gcTime=30000 → 同 KB burst 内多个 useQuery 自动 dedup 成 1 个 detail 网络请求 |
| `web/src/components/list-filter-bar/interface.ts` | `FilterCollection` 加 `acceptCustomValues?: boolean` 类型 |
| `web/src/components/list-filter-bar/filter-popover.tsx` | `acceptCustomValues=true` 时, 搜索框输入找不到精确匹配 → 注入虚拟选项 `+ <输入值>`, 勾它就等于按这个 tag 筛选 |
| `web/src/pages/dataset/dataset/use-select-filters.ts` | tags / customer_tags 按 count 排序 top 50 截断 (避免数千 unique tag 把页面卡死), 标 `acceptCustomValues: true` |

### 2.3 基础设施改动 (同事帮做 + 我帮配)

- zy 上把 mysql/es/milvus/milvus-etcd/milvus-minio/redis 从 HDD `/data/` 搬到 NVMe `/home/epro/project/ragflow/data/`
- MinIO 保留 HDD 不动
- MySQL 端口从 39306 改 **13306**, 密码从 infini_rag_flow 改 **hzxykj**
- ES/Redis/Milvus/MinIO 密码不变 (仍 infini_rag_flow)

### 2.4 234 debug-remote 容器配置 (compose env)

```yaml
command:
  - --enable-adminserver
  - --workers=6                  # 6 task_executor
environment:
  - MYSQL_HOST=zy.yunds.cn
  - MYSQL_PASSWORD=hzxykj
  - MYSQL_PORT=13306
  - REDIS_HOST=zy.yunds.cn
  - REDIS_PORT=26379
  - REDIS_DB=9                   # 跟 zy 生产 db=2 隔离
  - ES_HOST=zy.yunds.cn
  - ES_PORT=29200
  - MILVUS_HOST=zy.yunds.cn
  - MILVUS_PORT=29530
  - MINIO_HOST=zy.yunds.cn
  - MINIO_PORT=29000
  - VISION_OCR_CONCURRENCY=4     # 8→4 减 OCR timeout
  - MAX_CONCURRENT_TASKS=2
```

### 2.5 234 debug-remote 容器挂载的 hot-mount 文件 (12 个)

```
/backup/__init__.py                       → /ragflow/api/apps/__init__.py
/backup/document_app.py                   → /ragflow/api/apps/document_app.py
/backup/kb_app.py                         → /ragflow/api/apps/kb_app.py
/backup/doc.py                            → /ragflow/api/apps/sdk/doc.py
/backup/task_service.py                   → /ragflow/api/db/services/task_service.py
/backup/document_service.py               → /ragflow/api/db/services/document_service.py
/backup/doc_metadata_service.py           → /ragflow/api/db/services/doc_metadata_service.py
/backup/pdf_parser.py                     → /ragflow/deepdoc/parser/pdf_parser.py
/backup/milvus_conn.py                    → /ragflow/common/doc_store/milvus_conn.py
/backup/milvus_sync_api.py                → /ragflow/api/apps/restful_apis/milvus_sync_api.py
/backup/service_conf-remote.yaml.template → /ragflow/conf/service_conf.yaml.template
(前端 dist 直接复制了, 不是 ro-mount)        → /ragflow/web/dist/
```

### 2.6 234 debug-remote 前端部署

- 本地 `cd D:/ragflow/web && NODE_OPTIONS=--max-old-space-size=16384 npm run build` (52s)
- 打包 `tar -czf /tmp/ragflow-web-new.tar.gz dist`
- scp 上 234 → 解到 `/tmp/ragflow-new-web/dist/`
- `docker cp` 进容器 + `mv dist dist.bak.2026-05-15; mv /tmp/dist-new dist`
- nginx reload, 浏览器 Ctrl+Shift+R 验证

---

## 3. 验证过的关键指标对比

### 3.1 启动时间 (init_llm_factory 串行 1000 个 SQL)

- HDD: 200+ s
- SSD: **29 s** (快 7x)

### 3.2 chunks-POST 写性能 (batch 解析 10 个 doc)

| 操作 | HDD | SSD |
|---|---|---|
| step5b batch UPDATE 10 行 | 1097 ms | **55 ms** (20x) |
| bulk_insert per task | 614 ms | **68 ms** (9x) |
| chunks-POST background DONE | 5-12 s | 2.6-10 s |
| chunks-POST 主路径 | 1.5-2.8 s | **0.25-1.3 s** |

### 3.3 列表/详情接口

| 接口 | HDD + 旧代码 | NVMe + 新代码 (debug-remote) |
|---|---|---|
| doc-list sql_get_by_kb_id | 4-12 s | **0.6-1.7 s** |
| doc-filter sql_filter | 1-6 s | **0.7-2 s** |
| kb-detail total | 1-3 s, spike 12s | **0.1-0.2 s** |
| chunks-POST route FULL | 1.5-2.8 s | **0.25-0.4 s** |

### 3.4 浏览器看的端到端响应 (打开 facee27c KB 23916 doc)

| 接口 | 改前 (今天第一次截图) | ES 修复后 (用户截图 2) | 前端改+部署后 (待用户验证) |
|---|---|---|---|
| detail | 4.5 s | **1.07-1.40 s** (4 个请求合 1?) | 期望 1 个 detail 请求 |
| list | 4.3 s | 1.31 s | 1 s 左右 |
| filter | 4.7 s | 1.40 s | 1 s 左右 (filter 全表扫不能再快) |
| knowledge_graph | 4.5 s | 1.30 s | 不动, 独立接口 |
| tags 下拉 | 卡死 | 卡死 (后端没改) | 不再卡, top 50 + 自由输入 |

---

## 4. **下次会话进来要测什么**

### 4.1 前端验证 (用户优先做)

浏览器 **Ctrl+Shift+R 强刷** http://192.168.0.234:49080/dataset/dataset/facee27c4ad011f1b64309feed90b974, F12 → Network → 勾"禁用缓存", 看:

| 检查项 | 期望 |
|---|---|
| 同 KB 进页面瞬间 detail 请求数 | 改前 3-4 个 → **现在 1 个** |
| 点筛选漏斗, Tags 下拉 | **不再卡死**, 只显示 top 50 |
| Tags 搜索框输入 `GB-50787` (不在 top 50 的) | 末尾出现 `+ GB-50787` 虚拟项, 勾它 submit 后能正确按这个 tag 筛 |
| 客户标签下拉 | 同上 |
| 整体页面 burst SLOW 数 | 应该比之前明显少 |

### 4.2 后端 OCR 重试 + 失败统计验证

batch 解析触发后, doc 详情 progress_msg 末尾出现:
```
WARN OCR failed N/M pages; pages=[3,7,12,...]. Content from these pages is missing — consider re-parse this doc.
```
则说明 pdf_parser.py 改动生效。失败率应该比 VISION_OCR_CONCURRENCY=8 时低很多。

### 4.3 chunks-POST 主路径 / 批量解析

跑:
```bash
ssh root@192.168.0.234 'cd /backup && export RAGFLOW_API_KEY=ragflow-zPoykE4fKHlkko84chiNb_jZl6L00VmioobS9QGlSWM
nohup bash /backup/batch_start_parsing-remote.sh \
  --kb-id 3e9833be4ad111f1b64309feed90b974 --apply -y \
  --base http://127.0.0.1:49380 --batch 10 --status 2 --limit 50 \
  > /backup/batch_parse_$(date +%s).log 2>&1 &'
```

期间浏览器一直刷列表, **预期 SLOW 计数 << 改前**。

---

## 5. **未完待办** (用户决定时间点)

### 5.1 高优 — 合并代码到 zy 39080 (生产)

234 debug-remote 全套优化验证完后, 把 9 个 .py + 前端 dist 推到 zy 上的 ragflow-qh 容器。

zy 39080 还是旧代码, 这是为啥 zy 用户感受不到任何优化。**用户决定具体什么时候做**。

操作类比 234: 
1. scp 9 个 .py 到 zy `/data/.../qh-hotmount/` (或参考 234 /backup 路径)
2. 修改 zy 的 docker-compose-qh.yml (或 qh-zy.yml) 加 ro-mount 行
3. 推 dist 到 zy nginx 静态目录
4. `docker compose up -d --force-recreate ragflow-qh`

### 5.2 中优 — pdf_parser OCR 失败重新触发的工具

目前 `WARN OCR failed N/M pages` 只是显示, 用户得手动判断哪些 doc 内容缺失要重跑。可以做:
- 加一个 admin API: 扫所有 progress_msg 有 "WARN OCR failed" 的 doc, 批量 cancel + 重新触发
- 或者前端列表加"内容残缺"标签筛选

### 5.3 低优 — knowledge_graph 接口优化

knowledge_graph 接口约 1.3 s, 今天没碰。要优化:
- 看 retriever.search 返回 graph JSON 大小
- 加缓存层 (graph 数据更新频率低)
- 公网传输 graph JSON 也是开销

### 5.4 低优 — MySQL 配置调优 (现在不必要做了)

`docs/qh/2026-05-15-mysql-tuning.md` 写的那套参数 (`innodb_buffer_pool_size=16G` 等) 在迁 SSD 后边际收益小, **不急做**。

---

## 6. 给下次会话快速接续

1. **测试入口**: 浏览器 Ctrl+Shift+R 刷 http://192.168.0.234:49080/dataset/dataset/facee27c4ad011f1b64309feed90b974
2. **回滚前端** (出问题): `ssh root@192.168.0.234 'docker exec docker-ragflow-qh-debug-remote sh -c "cd /ragflow/web; mv dist dist.failed; mv dist.bak.2026-05-15 dist"'`
3. **回滚后端某个 .py** (出问题): scp 旧版到 /backup/, docker compose up -d --force-recreate
4. **完整 rollback 到 14 号晚版本**: 改回 docker-compose-qh-debug-remote.yml 旧 commit (没记 hash, 但每个改动 sed 都看见过)

关键 memory:
- [[reference-ssh-234-scp]] — 234 上 scp 套路
- [[project-zy-ssd-migration-2026-05-15]] — SSD 迁移状态
- [[feedback-framework-change-caution]] — 别再随便提改启动框架的方案

---

## 7. 16:00-21:00 续:代码清理 + code review + silent_callback 修复

### 7.1 去除所有"插桩"日志,只保留功能性改动

用户审核要"功能感觉的代码",所以把整套 timing/diagnostic logging 撤掉了:

- **整段 revert**(纯插桩,无功能改动):
  - `api/apps/__init__.py` — `[qh:access]` middleware + inflight/concurrency snapshot
  - `api/apps/document_app.py` — list/filter 计时 + `_qh_diag_snapshot` 慢路径诊断
- **保留功能,去掉计时**:
  - `api/apps/kb_app.py` — 只保留 `FORCE INDEX (idx_document_kb_size)` 替代 ORM `SUM(size)`
  - `api/apps/sdk/doc.py` — 保留 fire-and-forget 拆分 + step5b 批 UPDATE,去 `[qh:chunks-POST]` 全套计时
  - `api/db/services/task_service.py` — 保留 `skip_meta_update` 参数,去 9 段细分计时

最终 diff:1006 行 → 639 行。

### 7.2 code review 找出 5 个真问题(都修了)

| 等级 | 问题 | 文件 | 修法 |
|---|---|---|---|
| M1 | FORCE INDEX 索引不存在 → 500 | `kb_app.py` | 包 try/except,失败 fallback 走 ORM |
| M4 | step5b `process_begin_at` 用 `datetime.now().replace(microsecond=0)`,跟 `begin2parse` 用 `get_format_time()` 格式不一致 | `sdk/doc.py` | 改 `get_format_time()` 统一 |
| L1 | `_mark_docs_failed` 用魔法字符串 `"4"` | `sdk/doc.py` | 改 `TaskStatus.FAIL.value` |
| L2 | `_process_one` 函数体内 `import time as _time` | `pdf_parser.py` | 挪到文件顶 |
| L3 | `filter-popover.tsx` `label: \`+ ${trimmed}\` as any` | `web/...` | 去 `as any`(FilterType.label 本就允许 string) |
| L5 | 21 个 `qh-b64-*.txt` 临时文件不在 .gitignore | `.gitignore` | 加 3 行 |

修完 scp 8 个 .py 到 234:/backup/,`docker compose up -d --force-recreate`。

### 7.3 dist 也热挂载(防 force-recreate 丢前端)

发现 `--force-recreate` 把 `docker cp` 进去的 dist 整个干掉,前端回到镜像里的老版本(2026-05-13)。
解法:把 dist 也搬到 /backup/,compose 加一行 `- /backup/dist:/ragflow/web/dist:ro`,以后 npm build → tar → scp → 解压到 /backup/dist/ 就行,**不用动容器**(bind mount 实时跟随)。

完整流程:
```bash
cd D:/ragflow/web && npm run build && tar -czf dist.tar.gz dist
scp dist.tar.gz root@192.168.0.234:/backup/
ssh root@192.168.0.234 'cd /backup && mv dist dist.bak.$(date +%H%M%S) && mkdir dist.new && tar -xzf dist.tar.gz -C dist.new && mv dist.new/dist dist && rmdir dist.new'
```

### 7.4 切 REDIS_DB 9 → 10(用户要求隔离)

debug-remote 容器 env 改 `REDIS_DB=10`,清空环境从头开始。
顺便发现:**Redis stream consumer group 死 worker 不会被新 worker 自动接管**。
14 条 pending 卡在老 6 个 consumer 的死灵魂里,新 worker(`fb6b4b805e86_*`)看不到。
写了 `/backup/reap_stale.py` 一次性:
1. XPENDING 拉所有 stale consumer 的 pending IDs + 对应 doc_id
2. XACK 全部消息
3. XGROUP DELCONSUMER 删死灵魂
4. MySQL `UPDATE document SET run='4', progress=-1, progress_msg='orphaned RUNNING task reaped...'`

清完 14 个 doc → FAIL,consumer 只剩新 2 个。

### 7.5 vLLM timeout 雪崩 + 真根因诊断

batch_start_parsing 跑起来后,看到一波 doc 卡在 RUNNING 不动。`docker logs | grep 'Request timed out'`:
- 10 分钟 **476 个 timeout**,972 次 SDK retry,**6 个 doc 直接 FAIL**

挖代码挖到 ragflow 的 3 个设计缺陷,**这是雪崩的真正根因**(我下午加的 `_process_one` retry **没生效**):

1. **`rag/app/picture.py:vision_llm_chunk`**:catch 异常 → `callback(-1, str(e))` → return ""。
   `_process_one` 的 `except Exception` 永远不会进 — vision_llm_chunk 不抛异常,我们 retry 时**每次都触发一次 `callback(-1)` 副作用**。

2. **`api/db/services/task_service.py:298 TaskService.update_progress`**:
   > Only updates if the current progress is not -1 AND (new is -1 OR > existing)
   
   task.progress 一旦 = -1 就**永久锁死**,后续 `set_progress(0.58)` 全部静默丢弃。

3. **`api/db/services/document_service.py:1109 _sync_progress`**:
   ```python
   if 0 <= t.progress < 1: finished = False  # -1 不满足, finished 留 True
   if t.progress == -1: bad += 1
   if finished and bad: prg = -1, status = FAIL
   ```
   单 task progress=-1 → doc 立刻被标 FAIL,**整 doc 永久回不来**。

死循环:第 1 页 timeout → callback(-1) → task 锁死 -1 → 2 秒后 _sync_progress 标 doc FAIL → 后续 page 即使成功也徒劳。

### 7.6 silent_callback 修复(方案 A)

`_process_one` 包一层 `_silent_retry_callback`,屏蔽 `prog < 0` 的 callback 调用。
3 次 retry 期间任何 -1 都不上报,**真 3 次都失败才认输**(走原 page="" 跳过逻辑,task 继续跑其它 page,doc 不被一页失败拉到 FAIL)。

```python
def _silent_retry_callback(prog, msg=""):
    if prog is not None and prog < 0:
        return  # 屏蔽 retry 期间的错误上报
    if callback is not None:
        callback(prog, msg)
```

### 7.7 并发参数最终配置(debug-remote)

经过 workers=6 → 2 → 6 三轮调整,最终落在:

| 参数 | 值 | 含义 |
|---|---|---|
| `--workers` | 6 | 6 个 task_executor |
| `MAX_CONCURRENT_TASKS` | 1 | 每 worker 同时 1 个 doc |
| `VISION_OCR_CONCURRENCY` | 2 | 单 doc 内 2 页并发 OCR |
| 总 vLLM 并发上限 | 12 | 6 × 2 |

理由:GPU 8 张 0% 显示 vLLM 有容量,先回到中等并发,silent_callback 保底防雪崩。
fineserver GPU 实测 5 张 50-70% 利用率,跑得动。

### 7.8 batch_start_parsing 脚本两个版本的坑

fineserver 上跑生产用 `batch_start_parsing.sh`(非 remote),走 `docker exec mysql ...`。
234 跨网段用 `batch_start_parsing-remote.sh`,走 `docker run --network host`。

fineserver 上的 MySQL 容器叫 **`mysql`**(不是 `ragflow-mysql`),密码 `hzxykj`,端口 3306。
非 remote 脚本默认 `MYSQL_CONTAINER=ragflow-mysql + MYSQL_PASSWORD=infini_rag_flow` → fineserver 必须 export 覆盖:

```bash
export MYSQL_CONTAINER=mysql
export MYSQL_PASSWORD=hzxykj
```

`-remote` 版本在 fineserver 上**走不通**,因为 Podman bridge 把 3306 暴露在 bridge IP 上,`--network host` 的临时容器连 127.0.0.1:3306 直接 (111) Connection refused。

### 7.9 生产 ragflow-qh 还没装今天的修复(用户决定不推)

zy 生产容器(39080)还是早上的代码,**没有**:
- silent_callback 防 -1 副作用
- FORCE INDEX (idx_document_kb_size)
- ES condition push doc_ids
- 两步查询 get_by_kb_id
- chunks-POST fire-and-forget
- queue_tasks skip_meta_update

用户暂时不推,先用 234 调试容器跟生产代码并行验证。
**生产跑 batch 还是会撞**早上那种 12 路并发 + VLLM 雪崩的死循环。下次会话决定是否推。

---

## 8. 2026-05-16 续:fineserver OCR 整机宕机 + 项目大瘦身

### 8.1 fineserver 凌晨炸了 — vLLM 看门狗自杀 + 4 个放大器把整机干瘫

**事故时间**: 2026-05-16 06:05 ~ 13:14(~7 小时整机不可达,SSH 断,只能物理重启)

**死亡名单**:
- 实例 0/1 — 5-14 19:44 前就死(本次事故前的旧账)
- 实例 2 — 5-16 06:05:40 死
- 实例 6 — 5-16 07:28 死
- 实例 3 — 5-16 10:42 死
- 实例 4/5/7 — 活着

**根因(查到了 vLLM 源码)**: 实例 2 的 log 第 130517 行抓到:

```
06:04:38  Added request c5824f58
06:05:39  Engine iteration timed out. This should never happen!
06:05:40  asyncio.exceptions.CancelledError → TimeoutError → AsyncEngineDeadError
06:44:19  NCCL: Could not acquire GIL within 300 ms on exit, possible GIL induced hang
```

`vllm/engine/async_llm_engine.py:856`:
```python
async with asyncio_timeout(ENGINE_ITERATION_TIMEOUT_S):  # 默认 60s !!
```

vision OCR 单 step 处理大 prompt 一炸 60s → vLLM 把自己 engine loop 杀掉永久死,**不会自愈**。
3 个实例同一秒(5-13 17:07:04 历史日志也是同步崩)→ 不是显卡问题,是系统性 bug。

### 8.2 因果链:为啥从 1 个 vLLM bug 烧到整机不可达

**vLLM 看门狗只是导火索**,4 个放大器叠加才烧穿系统:

1. **NCCL exit GIL hang**(vLLM/PyTorch 已知 bug):死进程退不掉,**45 GB × 3 = 135 GB GPU 显存被锁**
2. **`[auth-debug]` 日志爆炸**:OCR wrapper 把整个 request body(含 base64 image)打 log,单文件 17-33 GB,**99.93% 是 base64 噪音**,磁盘 IO 100%
3. **ragflow 无熔断**:OCR 死了 ragflow 还在 96 路狂打,SDK × 3 重试 × 页级 × 3 = **324 路无效 TCP 连接 60s 才超时**
4. **silent_callback 未推生产**:本次 §7.6 的修复只在 234 debug-remote,fineserver 上 task.progress 还是被 -1 锁死,doc 集体 FAIL

→ CPU/内存/FD/网络/磁盘全线告急 → sshd 调度排不上 → 整机不可达 → 物理重启

### 8.3 修复方案(双线推进:止血 + 长期)

**P0 立即止血(下次重启窗口一起做)**:

| 改动 | 值 | 说明 |
|---|---|---|
| `VLLM_ENGINE_ITERATION_TIMEOUT_S` | 60 → **1200** | 注意:不是 600,要 > wrapper 600s,否则两边临界值会同步炸 |
| OCR wrapper `[auth-debug]` log | 关 | 99.93% 磁盘消耗都是这个,顺便配 logrotate |
| ragflow `VISION_OCR_CONCURRENCY` | 8 → **4** | 总并发 96 → 24,先解压 OCR 集群 |
| ragflow `MAX_CONCURRENT_TASKS` | 2 → **1** | 同上,单进程 1 doc |
| `silent_callback` 推 fineserver 生产 | 必做 | 没这个改动,所有上面的也救不回 doc |

**P0 加 3 层熔断(本次事故核心教训,详见报告 §7.1)**:

| 层 | 触发 | 动作 |
|---|---|---|
| 端点级 | 单端点 1min 失败率 > 50% | 摘掉 60s,探活恢复 |
| 集群级 | 全端点不健康 | 暂停整个 ragflow 解析队列,doc **保持 PENDING 不标 FAIL** |
| 文档级 | 单 doc OCR 失败 ≥ 3 次 | 标 FAIL,不再自动重试 |

**最简止血实现(1 天可上线)**:

```bash
# fineserver cron: 每分钟探活 8 端点
* * * * * /usr/local/bin/check_ocr_health.sh

# 不健康 < 3 → SET ragflow:ocr_paused 1 EX 300
# 健康恢复 → DEL ragflow:ocr_paused (主动清, 加快恢复)
```

ragflow `task_executor.py` 主循环加 3 行:
```python
if REDIS_CONN.get("ragflow:ocr_paused"):
    time.sleep(30); continue
```

**关键回答用户问题**:
- 1200s 不等于"请求等 1200s",实际请求 2-30s 就返回,1200s 是 vLLM 自杀阈值兜底
- 大 PDF 不会触发熔断(silent_callback 吃单页失败),只有压力把端点压崩才触发集群暂停
- 谁通知 ragflow 恢复? — 没人,redis key TTL 自然过期 / cron 主动 DEL,**纯自愈**

### 8.4 写了完整事故报告 HTML

[`docs/qh/2026-05-16-deepseek-ocr2-fineserver-outage.html`](2026-05-16-deepseek-ocr2-fineserver-outage.html)

包含:
- 9 段叙述(概要 / 影响 / 时间线 / 根因 / 因果链 / 立即修复 / 长期修复 / SOP / 附录)
- 3 张 SVG 图(横向时间线 / 因果放大链 / 熔断前后对比)
- 8 项长期 todo(分 P0/P1/P2,带负责方)
- 重启 SOP(7 步可复制粘贴)
- 附录 A: 抢救命令清单
- 附录 B: traceback 留档(05-13 和 05-16 两次同款崩溃)

打开 HTML 直接看,SVG 内嵌不依赖外部资源,可打印 PDF。

### 8.5 项目大瘦身 — 待提交改动盘点 + 回滚 6 个 HDD-era 优化

用户要"尽可能保证 ragflow 少魔改,减少后续升级麻烦",做了完整盘点,把 15 个改动按"和 SSD 关系 × 魔改深度"分 4 类:

| 分类 | 文件数 | 决策 |
|---|---|---|
| 🔴 SSD 完全无关,修复/功能型 | 5(pdf_parser.py + 4 前端) | **保留** |
| 🟢 HDD-era 性能优化,SSD 后不需要 | 4(get_by_kb_id 两步 / FORCE INDEX / skip_meta_update / fire-and-forget) | **回滚** |
| 🟡 SSD 后保留(原因不是 IO) | 3(ES 推 doc_ids / get_filter_by_kb_id 删 JOIN / idx_document_kb_size) | 用户决定一起回滚 |
| ⚪️ 部署/文档/工具 | 周边文件 | **保留** |

**实际执行**:用户决策只保留 🔴 + ⚪️,🟢 + 🟡 全回滚。

### 8.6 回滚操作 — stash 备份 + checkout HEAD

```bash
# 1. 全量 stash 备份(撤回点)
git stash push -u -m "qh-fork backup 2026-05-16 全量备份(SSD-era rollback前)"
git stash apply   # 重新 apply 回工作区, stash 留着

# 2. 撤回 6 个文件回 HEAD
git checkout HEAD -- \
  api/db/services/document_service.py \
  api/apps/kb_app.py \
  api/db/services/task_service.py \
  api/apps/sdk/doc.py \
  api/db/services/doc_metadata_service.py \
  api/db/db_models.py
```

**最终工作区**(回滚后):

| 文件 | 类别 |
|---|---|
| `deepdoc/parser/pdf_parser.py` | 🔴 silent_callback + retry + VISION_OCR_CONCURRENCY |
| `web/src/hooks/use-knowledge-request.ts` | 🔴 React Query dedup |
| `web/src/components/list-filter-bar/filter-popover.tsx` | 🔴 acceptCustomValues |
| `web/src/components/list-filter-bar/interface.ts` | 🔴 FilterCollection 接口 |
| `web/src/pages/dataset/dataset/use-select-filters.ts` | 🔴 tags top 50 截断 |
| `docker/docker-compose-qh-zy.yml` | ⚪️ 部署 |
| `docker/docker-compose-qh-debug.yml` | ⚪️ 部署(新建) |
| `.gitignore` | ⚪️ 加 qh-b64-* 忽略 |
| `scripts/probe_chunks.sh` | ⚪️ 运维脚本(新建) |
| `docs/qh/*.md` + `*.html` | ⚪️ 自家文档 |

**diff 体量对比**:

| | 回滚前 | 回滚后 |
|---|---|---|
| 行数 | 836 行(666+ / 170-) | **384 行(332+ / 52-)** |
| 文件 | 15 | 9 |
| ragflow 内核 | 7 backend + 4 frontend | **1 backend + 4 frontend** |

**减 ~54% diff 体量**。后续升级 ragflow 上游冲突面大幅缩小。

### 8.7 安全网 — stash@{0}

```
stash@{0}: On main_qh: qh-fork backup 2026-05-16 全量备份(SSD-era rollback前)
```

需要找回任何被撤的改动:
```bash
git stash show -p stash@{0} -- api/apps/sdk/doc.py            # 看 diff
git checkout stash@{0} -- api/apps/sdk/doc.py                  # 重新拿回
git stash drop stash@{0}                                       # 彻底清理(确认不要时)
```

### 8.8 下次会话进来要测什么 / 决定什么

**优先级 1 (止血,几小时内必须做)**:
1. fineserver 上改 `start-786X-Y.sh` 加 `VLLM_ENGINE_ITERATION_TIMEOUT_S=1200`
2. fineserver 上改 `[auth-debug]` log(截断 base64 或直接注释)
3. fineserver 上 ragflow 改 `VISION_OCR_CONCURRENCY=4` + `MAX_CONCURRENT_TASKS=1`
4. **必须**先停 ragflow 解析队列再起 5 个死实例(0/1/2/3/6),不然刚起就被打挂
5. silent_callback 推 fineserver 生产(scp pdf_parser.py + mount)
6. 重启后单 doc 试水,看不到 "Background loop has errored already" 才放大批量

**优先级 2 (1 周内)**:
1. 加 redis 熔断开关 + cron 探活(参考 §8.3 实现样例)
2. ragflow task_executor 主循环加 3 行 check

**优先级 3 (项目层面)**:
1. SSD 上对当前精简版做 doc-list / kb-detail / chunks-POST 基线测试
2. 测试结果决定:`pdf_parser.py` silent_callback 修复是否 PR 给上游 ragflow
3. `VISION_OCR_CONCURRENCY` 也是 PR 候选(自部署用户都用得上)
4. 前端 4 项是 PR 候选(React Query dedup / acceptCustomValues / tags 截断)

**关联 memory**:
- [[feedback-hotfix-backup-dir]] — 234 上 /backup/ 套路
- [[reference-ssh-234-scp]] — 234 scp 套路
- [[feedback-framework-change-caution]] — 别随便提改启动框架
- [[feedback-ragflow-set-progress-sticky]] — set_progress(-1) 锁死整个 doc 这是死路

---

## 9. 下次会话快速接续 checklist

1. **状态**: 项目精简完成(836 → 384 行),stash@{0} 备份 6 个回滚的文件
2. **未做**: fineserver 5 个死实例还没起;ragflow 还在 96 路并发配置;`[auth-debug]` log 还在打 base64
3. **关键文档**: [`2026-05-16-deepseek-ocr2-fineserver-outage.html`](2026-05-16-deepseek-ocr2-fineserver-outage.html)(整套修复方案 + SOP)
4. **进入 fineserver 第一步**:`ls -lh /home/hoo/deepseek-ocr2/.../deepseek_ocr2_server/*.log` 看磁盘还够不够,然后按报告 §8 SOP 走

