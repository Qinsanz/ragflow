# 文档扩展字段 ext_json 修改说明

> 在 `Document` 上新增一个**自由文本/JSON** 扩展字段，支持上传时填写、列表显示、单/批量更新、子串检索，并同步落到 ES 与 Milvus 的 chunk。

---

## 一、字段命名

| 层 | 字段 | 类型 | 上限 |
|---|---|---|---|
| MySQL | `document.ext_json` | `LongTextField` → `LONGTEXT` | **4 GB** |
| ES（chunk 索引） | `ext_tks` | text + whitespace 分析器（`*_tks` 动态模板） | 单 token ≤32KB，整字段无上限 |
| ES（doc meta 索引） | `meta_fields.ext_json` | 内嵌于 meta_fields JSON | 4 GB（同 MySQL） |
| Infinity（chunk 索引） | `ext_tks` | varchar + `["rag-coarse","rag-fine"]` | 变长无限制 |
| Milvus（chunk 集合） | `ext_json` | `VARCHAR(65535)` + `INVERTED` | **64 KB**（写入时截断到 65530 + WARN log） |

> 用户语义：单文本，自由 JSON / 长链接 / 任意备注。Milvus 是兜底副本，超过 64KB 仅在 Milvus 那一份截断，MySQL/ES 完整保留。

---

## 二、修改文件清单

### 2.1 后端

| 文件 | 修改 |
|---|---|
| `api/db/db_models.py` | `Document` 加 `ext_json = LongTextField(...)`；`migrate()` 末尾 `alter_db_add_column` |
| `api/apps/document_app.py` | `upload()` 解析 form `ext_json`；`list_docs()` 解析 `ext_keyword`/`has_empty_ext`/`has_non_empty_ext`；新增 `POST /v1/document/update_ext`、`POST /v1/document/bulk_update_ext` |
| `api/db/services/file_service.py` | `upload_document()` 增加 `ext_json` 入参，写入 doc 字典 |
| `api/db/services/document_service.py` | `get_by_kb_id()` 增加 `ext_keyword`（DB 侧 `LIKE`）和 `has_empty_ext`/`has_non_empty_ext` 过滤；`get_filter_by_kb_id()` 返回 `empty_ext` / `non_empty_ext` 计数 |
| `rag/svr/task_executor.py` | chunk 解析时从 `DocMetadata.ext_json` 读取，写入 `doc["ext_tks"]`；若 metadata 索引未填，再退化读 MySQL `Document.ext_json` |
| `rag/nlp/search.py` | `get_filters()` 增加 `req["ext_kw"] → condition["ext_tks"]`（子串） |
| `rag/utils/es_conn.py` | `search()` 中将 `condition["ext_tks"]`（str）翻译成 `match_phrase` |
| `common/doc_store/infinity_conn_base.py` | `equivalent_condition_to_str()` 中将 `ext_tks`（str）翻译成 `filter_fulltext(...) OR LIKE '%...%'` |
| `conf/infinity_mapping.json` | 新增 `ext_tks` 字段定义 |
| `common/doc_store/milvus_conn.py` | `ensure_collection()` 增加 `ext_json VARCHAR(65535)` 字段；`_scalar_index_params()` 加 `ext_json INVERTED`；`insert()` 处理 `ext_json`，写入前截断到 65530 字符并 WARN，且向后兼容旧 schema（无 `ext_json` 字段时跳过） |
| `rag/utils/milvus_sync.py` | `sync_chunks_to_milvus` 从 ES `_source` 多拉一个 `ext_tks`，转成字符串塞进 `chunk["ext_json"]`；新增 `submit_milvus_ext_sync()` + `sync_milvus_after_ext_update()`，独立线程池 `MILVUS_EXT_SYNC_WORKERS` |

### 2.2 前端

| 文件 | 修改 |
|---|---|
| `web/src/interfaces/database/document.ts` | `IDocumentInfo` 加 `ext_json?: string` |
| `web/src/utils/api.ts` | 加 `updateDocumentExt`、`bulkUpdateDocumentExt` URL |
| `web/src/services/knowledge-service.ts` | 加 `document_update_ext` / `document_bulk_update_ext` |
| `web/src/components/file-upload-dialog/index.tsx` | 上传表单增加 `ext_json` Textarea |
| `web/src/hooks/use-document-request.ts` | `useUploadNextDocument` mutation 透传 `ext_json` 到 FormData |
| `web/src/pages/dataset/dataset/use-upload-document.ts` | 透传 `ext_json` 给 mutation |
| `web/src/pages/dataset/dataset/use-edit-document-ext/index.ts` | 新建 hook |
| `web/src/pages/dataset/dataset/edit-ext-modal/index.tsx` | 新建编辑弹窗（Textarea） |
| `web/src/pages/dataset/dataset/use-bulk-edit-ext/index.ts` | 新建批量编辑 hook |
| `web/src/pages/dataset/dataset/bulk-edit-ext-modal/index.tsx` | 新建批量编辑弹窗（覆盖式 Textarea） |
| `web/src/pages/dataset/dataset/use-dataset-table-columns.tsx` | 新增 `ext_json` 列（默认显示，截断 + Tooltip 全文 + 点击触发编辑） |
| `web/src/pages/dataset/dataset/dataset-action-cell.tsx` | 行操作区增加 `Braces` 编辑按钮 |
| `web/src/pages/dataset/dataset/dataset-table.tsx` | 集成 `useEditDocumentExt` + `EditExtModal` |
| `web/src/pages/dataset/dataset/use-bulk-operate-dataset.tsx` | 批量菜单增加 `bulk-edit-ext` |
| `web/src/pages/dataset/dataset/index.tsx` | 集成 `BulkEditExtModal` |

---

## 三、HTTP API

### 3.1 上传时填写 ext_json

```
POST /v1/document/upload
Content-Type: multipart/form-data

kb_id=<kb_id>
tags=["t1","t2"]            # 可选
ext_json=<free-form text>   # 可选，长文本 / JSON / URL，无校验
file=<file>
```

### 3.2 列表查询过滤

```
POST /v1/document/list?kb_id=<kb_id>
{
  "ext_keyword": "https://",          // 子串包含；MySQL 走 LIKE
  "has_empty_ext": false,             // 与 ext_keyword 互不冲突；优先二选一
  "has_non_empty_ext": false
}
```

返回 `docs[*].ext_json` 已经在通用字段里。

### 3.3 单文档更新（覆盖）

```
POST /v1/document/update_ext
{ "doc_id": "<id>", "ext_json": "<new content>" }
```

写完顺序：MySQL → DocMetadata（`meta_fields.ext_json`）→ chunk `ext_tks`（ES/Infinity）→ 异步 Milvus。

### 3.4 批量更新（覆盖）

```
POST /v1/document/bulk_update_ext
{ "doc_ids": ["id1","id2"], "ext_json": "<new content>" }
```

每个 doc 都用同一份 `ext_json` 覆盖。Milvus 同步按 (tenant, kb) 分桶后异步触发，不阻塞响应。

### 3.5 检索按 ext 子串过滤

`req` 里加 `"ext_kw": "<substring>"`，即可在 chunk 检索时把 `ext_tks` 命中子串作为 filter（ES `match_phrase`、Infinity `filter_fulltext OR LIKE`）。

---

## 四、数据流

```
                      上传 / 编辑
                            │
                            ▼
              ┌──────────── MySQL document.ext_json ────────────┐
              │ (LONGTEXT, 4GB)                                  │
              │           ↓ 解析时读取                            │
              │      task_executor 写入 chunk.ext_tks             │
              │           ↓                                      │
              │   ES/Infinity chunk index (text/varchar)          │
              │           ↓ ES 更新成功后 fire-and-forget          │
              │   submit_milvus_ext_sync 异步同步到 Milvus         │
              │   (Milvus VARCHAR ≤65530, 超长截断+WARN)           │
              └──────────────────────────────────────────────────┘

              管理面 update_ext / bulk_update_ext
                            │
              ┌─────────────┼──────────────────────────────────┐
              ▼             ▼              ▼                    ▼
           MySQL       DocMetadata     ES/Infinity         Milvus(异步)
        ext_json   meta_fields.ext_json   ext_tks           ext_json
```

---

## 五、注意事项

1. **不会触发重新解析**。更新 ext_json 走"原地改 chunk + DocMetadata + 兜底 Milvus 同步"，与 tags 一致。
2. **Milvus 64KB 限制**：实际场景（长链接 + 一段 JSON）远小于 64KB；超长时 `MilvusConnection.insert` 截断到 65530 字符并 WARN，**MySQL/ES 完整保留**，因此**子串检索不受影响**。
3. **旧 Milvus collection 兼容（在线自动升级，仅 Milvus ≥2.5）**：
   - 老 collection 升级前没有 `ext_json` 字段。`MilvusConnection.ensure_collection()` 会**自动**调 `MilvusClient.add_collection_field()`（pymilvus 2.5+，本仓库锁定 2.6.12 客户端，**但服务端必须也是 ≥2.5.4**）在线把字段加上，进程内带缓存幂等。
   - 触发时机：用户在前端任何一次"保存 ext_json"（→`update_ext` / `bulk_update_ext`）→ 异步 `submit_milvus_ext_sync` → `sync_chunks_to_milvus.ensure_collection()` → 自动补字段；或手工调 `/api/v1/milvus/sync` 时入口处 `ensure_ext_field(tenant_id)` 一次扫整个租户全部 collection。
   - 用户视角：**新版 Milvus 升级老环境不用执行 SQL，也不用 drop & recreate**。第一次保存 ext_json 时会自动让旧 collection 长出 `ext_json` 字段并补 INVERTED 索引；存量行的 ext_json 默认值为 `""`（建字段时声明了 `nullable=True, default_value=""`）。
   - **服务端 <2.5 行为**：`AddCollectionField` RPC 返回 `UNIMPLEMENTED`。代码会：
     1. 第一次保存时 RPC 失败 → 打 1 条 WARN log → 把 collection 加进 `_ext_field_unsupported` 进程内放弃缓存
     2. 后续保存直接命中缓存 → 不再 RPC、不再刷日志
     3. `insert()` 检测 schema 没有 `ext_json` 字段 → 走兼容分支，**Milvus 写入照常成功**，只是这一份没有 ext_json 副本
     4. **MySQL/ES 完整保留 ext_json**，前端列表/编辑/检索（子串过滤走 ES）**完全不受影响**
   - 想让老 Milvus 那份也带 ext_json：drop 这个 collection（`milvus_conn.cleanup_empty_legacy_collections` 或 Attu 手动）→ 跑 `/api/v1/milvus/sync` → 用新 schema 重建。或升级 Milvus 服务端到 ≥2.5。
   - 标量索引补建（`ensure_scalar_indexes`）也做了 schema 检查：`ext_json` 字段在 collection 不存在时**自动跳过建索引**，不会拖挂 kb_id/doc_id/tag_kwd 的索引补建。
4. **DocMetadata 索引**：DocMeta `meta_fields` 是个 JSON blob，直接 upsert 整个 dict，无需额外建字段。
5. **list 性能**：`ext_keyword` 走 MySQL `LIKE %xxx%`，对 LONGTEXT 列在大数据量下可能慢，必要时改为前端二次过滤或加全文索引。
6. **行内点击**：列表 `ext_json` 列 Tooltip 完整内容（截断 800 字），点击单元格直接弹编辑窗。
