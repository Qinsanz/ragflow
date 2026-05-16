# parse 接口异步化 + ES/Milvus 批量删 — 任务进度

> 关联 commit: `71b0da887 perf(chunks-api): parse 接口线程化 + ES/Milvus 批量删, 用户无感切批`
> 关联文件: `api/apps/sdk/doc.py`、`common/doc_store/milvus_conn.py`、`docs/qh/2026-05-13-parsing-rerun-runbook.md`
> 状态: 代码已 commit; runbook 脱敏改动 unstaged 待本地测过

---

## 1. 起因

234 跑 `batch_start_parsing.sh --batch 50` 重跑历史 doc 时,前端用户感知整站卡顿:

- /document/list、retrieval 检索全部排队等;
- 卡的时段恰好是 `POST /api/v1/datasets/<id>/chunks` 单次接口 30~60s 的窗口;
- 但用户原以为卡发生在"任务派发前等待日志出现",实际是 chunks 接口本身没返回。

## 2. 根因

`POST /datasets/<id>/chunks` 原实现:

1. 对传入的 N 个 doc 串行同步处理 (N=50 时单次 30~60s);
2. 每个 doc: ES `delete_by_query` + Milvus `delete_by_doc_id` 单删 + MySQL 操作;
3. 函数本身签名 `async def`,但里面是同步阻塞 I/O,**直接堵 asgi 事件循环**;
4. 期间整个 ragflow_server 处理不了任何其它请求(包括前端用户检索/列表)。

外加副作用: 中途若有 doc 已经 RUNNING,前几个 doc 已 reset 后续 doc 报错,留下脏中间态。

## 3. 修复 (已 commit `71b0da887`)

| 层 | 改动 | 文件 |
|---|---|---|
| 异步化 | 抽出 `_parse_documents_sync` 通过 `asyncio.to_thread` 跑在 worker 线程,事件循环立即放出 | `api/apps/sdk/doc.py` |
| ES 批量 | `delete_by_query` N 次单删 → 单次 `terms` filter (`es_conn.delete` 已支持 list) | `api/apps/sdk/doc.py` |
| Milvus 批量 | 新增 `delete_by_doc_ids(tenant_id, doc_ids)`,一次 `doc_id in [...]` 扫所有 tenant collection | `common/doc_store/milvus_conn.py` |
| 原子性 | 校验+变更两阶段,all-or-nothing,消掉原脏中间态 | `api/apps/sdk/doc.py` |

依赖偏序保持不变:
`MySQL UPDATE run='1'` → `ES batch delete` → `Milvus batch delete` → `MySQL DELETE task` → `Redis queue_tasks` (per-doc)

预期收益:
- batch=50 时接口耗时 **30~60s → 2~3s**;
- 重跑期间前端检索/列表不再卡;
- `batch_start_parsing.sh` 可调回 `--batch 50` 拿高吞吐。

## 4. runbook 脱敏 (待 commit, unstaged)

`docs/qh/2026-05-13-parsing-rerun-runbook.md` 里 3 处字面 API key 替换为环境变量:

- L55: `Bearer ragflow-DnEY...` → `Bearer $RAGFLOW_API_KEY` (curl 改双引号支持 shell 展开)
- L203-204: `export RAGFLOW_API_KEY=ragflow-DnEY...` → 占位符 + 注释引导从 UI 生成
- L403: 速查表里的字面 key → 引导描述

L326 FAQ 引用未动 (本来就是说"看 RAGFLOW_API_KEY 环境变量")。

> 注: 该 key 已写进 git 历史,建议在 ragflow UI 撤销重发,避免日后被翻历史泄露。

## 5. 验证 checklist (本地重启后跑)

- [ ] `docker compose -f docker/docker-compose-qh.yml up -d` 起来正常,`ragflow-server` 容器健康;
- [ ] `POST /api/v1/datasets/<KB_ID>/chunks` body `{"document_ids": [50 个 doc]}`,接口在 5s 内返回;
- [ ] 接口返回期间,在另一 tab 打 `/document/list` / retrieval,响应时间正常 (不再被堵 30s+);
- [ ] 50 个 doc 都进入 RUNNING (`run='1'`) 状态,task_queue 里能看到任务;
- [ ] Milvus 中 50 个 doc 旧 chunks 已清空 (`utility.list_collections()` + query doc_id);
- [ ] 中途带一个已 RUNNING 的 doc 测原子性,期望整批回滚 (没有"前几个被 reset 后几个报错"的脏态);
- [ ] runbook 中 `curl` 复制粘贴跑通 (依赖 `$RAGFLOW_API_KEY` 已 export)。

测完没问题告知,我把 runbook 脱敏改动 commit 上去。

## 6. 还没做 / 后续

- runbook 脱敏 commit (等本地测完确认);
- 原历史 key 在 UI 端撤销重发 (运维操作,跟代码无关);
- 若 batch=50 用户仍觉得有微卡,可继续把 MySQL UPDATE 和 Redis queue_tasks 也批量化(目前每个 doc 各一次 round-trip),不过预期收益不大,先观测真实负载再决定。
