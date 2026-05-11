# 客户标签（customer_tags）功能实施方案 — Python 侧

> 作者：zhouqs · 编辑：claude (RAGFlow main_qh)
> 日期：2026-05-09
> 关联：`docs/qh/2026-03-17-tags-data-flow.md`（功能性 tags 现状）、
>      `./customer-tags-java-retrieval-spec.md`（Java 检索侧契约，同目录）

---

## 一、背景与目标

现有 `tags`（向量层为 `tag_kwd`）是「功能性标签」，与 `Knowledgebase.parser_config.tag_kb_ids`
绑定的 **auto-tagging** 链路（Tag KB + LLM few-shot 自动打标，见 `rag/app/tag.py`、
`rag/svr/task_executor.py` 中 `doc_content_tagging` 协程、`rag/prompts/generator.py`
的 `content_tagging`）配套存在。

业务侧需要新增一类 **客户标签 `customer_tags`**：

- **纯人工编辑**：单条更新 / 批量更新 / 上传时携带，**不接 auto-tagging**。
- 与现有 `tags` **平行存在、字段类型一致、检索语义一致**（数组 + IN 过滤，
  支持「未打标」= 空数组语义）。
- **粒度沿用 `tags`**：文档级 → chunk 级平铺（chunk 上落 `customer_tag_kwd`）。
- **本期闭环范围**：KB 写入侧（Python） + 检索接口侧（Python）。
  对话编排在 Java 侧实现（`maxkb4j`），由 java 直连 ES/Infinity/Milvus 完成检索过滤
  —— 见姊妹文档 `customer-tags-java-retrieval-spec.md`。

---

## 二、字段命名规范

| 层 | 字段名 | 类型 | 备注 |
|---|---|---|---|
| MySQL `document` | `customer_tags` | `ListField`（JSON 字符串，存 `["tagA","tagB"]`） | 文档级源 |
| MySQL `dialog` | （本期不加） | — | dialog 检索过滤在 Java 侧实现 |
| ES chunk index | `customer_tag_kwd` | `keyword` 数组（dynamic template 自动） | 走现有 `*_kwd` 通配 |
| Infinity chunk 表 | `customer_tag_kwd` | `varchar` + analyzer `whitespace-#` | 需要在 mapping 显式声明 |
| Milvus 集合 | `customer_tag_kwd` | `Array<VarChar>`，MaxCapacity=50 | 需要 schema 显式新增字段 |
| DocMetadata（中转） | `customer_tags` | JSON 数组 | `DocMetadataService` 同步入口 |

> **命名口径**：MySQL 列名 `customer_tags`（与 `document.tags` 同风格），
> 向量层一律 `customer_tag_kwd`（与 `tag_kwd` 同风格）。

---

## 三、数据流总览

```
┌───────────── 写入侧（Python） ──────────────┐
│                                             │
│  /document/upload                          │
│      tags=[…] customer_tags=[…]            │
│             │                              │
│             ▼                              │
│   FileService.upload_document              │
│             │                              │
│             ▼                              │
│   Document.tags / .customer_tags  (MySQL)  │
│             │                              │
│             ▼                              │
│   DocMetadataService                        │
│       tags / customer_tags                  │
│             │                              │
│             ▼                              │
│   task_executor.py 解析 → chunk            │
│       tag_kwd = doc.tags                    │
│       customer_tag_kwd = doc.customer_tags  │
│             │                              │
│             ▼                              │
│   ES / Infinity（双写）                     │
│   Milvus（milvus_sync 异步同步）            │
│                                             │
└─────────────────────────────────────────────┘

┌───────────── 检索侧（Python，本期闭环） ────┐
│                                             │
│  /retrieval, /chunk/retrieval_test          │
│   入参：tags / customer_tags                 │
│             │                              │
│             ▼                              │
│   SearchRetriever.search                    │
│       condition[tag_kwd] = tags             │
│       condition[customer_tag_kwd] = …       │
│             │                              │
│             ▼                              │
│   ES / Infinity 过滤（terms / IN）          │
│                                             │
└─────────────────────────────────────────────┘

┌───────────── 检索侧（Java，外部闭环） ──────┐
│  com.maxkb4j.* 直连 ES + Milvus              │
│  详见 customer-tags-java-retrieval-spec.md   │
└─────────────────────────────────────────────┘
```

---

## 四、改动清单（按优先级）

### P0 · 数据模型与 schema

#### 4.1 `api/db/db_models.py`
- **位置 1（模型声明）**：`Document` 类，紧贴 L913 `tags = ListField(...)` 之后。
- **改动 1**：
  ```python
  customer_tags = ListField(default=[], help_text="customer-edited tags", index=False)
  ```
- **位置 2（幂等迁移）**：`migrate_db()` 函数（L1483 起，L1486 之后任意位置追加）。
- **改动 2**：
  ```python
  alter_db_add_column(migrator, "document", "customer_tags",
                      ListField(default=[], help_text="customer-edited tags"))
  ```
  `alter_db_add_column`（L1340）内部已用 try/except 吞 MySQL 错误码 1060
  「Duplicate column」，重启幂等 —— 老库 / 新部署 / 混部环境一致行为。
- **`Dialog` 表本期不动**（对话级过滤在 Java 侧实现，由 java 仓那边同步加字段
  时通知本仓，避免双仓同时加列时序冲突）。

#### 4.2 老库 / 异构环境的自动迁移（关键约束）

**原则**：本期 customer_tags 字段必须**像现有 `ext_json` 字段一样**，
做到「**部署即兼容，无需人工 SQL，老环境/新环境/混部环境同行为**」。
RAGFlow 现有四个存储层都已经有自适应机制，新字段沿用即可（详见第五章）。
**不写独立 V<n>__*.sql 文件**，所有 schema 演进通过现有幂等入口承载。

- 新加列默认空数组 `[]`；对历史 chunk 不做回写（用户需求 #5）。
- 用户调 `update_customer_tags` 时由该接口负责把对应 doc 的 chunk
  在 ES/Infinity/Milvus 上的 `customer_tag_kwd` 更新过去。

#### 4.3 `conf/mapping.json`（ES）
- **不需要改**：L93-101 的 dynamic template 命中 `^.*_(kwd|id|ids|uid|uids)|uid$`，
  `customer_tag_kwd` 写入时自动建成 `keyword` + `similarity: boolean`。
- **老索引**：写入新字段时 ES 自动扩 mapping，不会少字段异常。

#### 4.4 `conf/infinity_mapping.json`
- **位置**：紧贴 L11 的 `tag_kwd` 行之后。
- **改动**：
  ```json
  "customer_tag_kwd": {"type": "varchar", "default": "", "analyzer": "whitespace-#"},
  ```
- **老表自适应**：`common/doc_store/infinity_conn_base.py`
  L88-96 已实现「发现 mapping 里的字段在表里没有就 `inf_table.add_columns`」
  的幂等逻辑，启动 / 写入时自动跑 —— 我们只改 mapping 不写迁移脚本。

#### 4.5 `rag/utils/infinity_conn.py`
- **位置**：L85-86 的字段→分析器映射段（`tag_kwd@ft_tag_kwd_whitespace-#`）。
- **改动**：增加 `customer_tag_kwd@ft_customer_tag_kwd_whitespace-#` 一行，
  以及任何对 `*_kwd` 进行白名单枚举的地方一并补上。
- **`equivalent_condition_to_str`** L179-182 对 `tag_kwd is empty` 有特殊语义
  （`IS NULL OR = '' OR = '[]'`），需要把 `customer_tag_kwd` 也纳入同一分支。

#### 4.6 Milvus 集合 schema（**修订：现网 v2.4.12 + 不支持 `array_length`**）

**关键事实**（reviewer 确认）：
1. 现网 Milvus v2.4.12 不支持 `add_collection_field`（≥2.5 才有）
2. 现网 v2.4 boolean expression **也不支持 `array_length()`**（≥2.5 才支持），
   只支持 `array_contains` / `array_contains_any` / `array_contains_all`
3. → 即使新建 collection 在 2.4 上含 customer_tag_kwd 字段，
   `customer_tags=[]` 也**不能**通过 Milvus expr 实现 NOT EXISTS 语义

**结论**：
- **新建 collection 仍然带 customer_tag_kwd 字段**（让未来升级 2.5 自然受益）。
- **Milvus 路径上的 expr 只下推非空多值过滤**（`array_contains_any`）；
  `customer_tags=[]` 的 NOT EXISTS 语义**完全不下推 Milvus**，由
  fusion 后置 post-filter 兜底（详见 §4.9）。
- **老 collection 缺字段** → `_ensure_field_on_collection` 调用
  `add_collection_field` 抛 `UNIMPLEMENTED` → 进 `_ext_field_unsupported`
  缓存 → insert 路径跳过 customer_tag_kwd（参考 ext_json 容错风格）。

**改动**：
- `ensure_collection` L342-353 FieldSchema 列表紧挨 `tag_kwd` 加一行：
  ```python
  FieldSchema(name="customer_tag_kwd", dtype=DataType.ARRAY,
              element_type=DataType.VARCHAR, max_capacity=50, max_length=128),
  ```
- `_scalar_index_params()` L381 增加 `customer_tag_kwd: {"index_type": "INVERTED"}`。
- `_ensure_ext_field_on_collection()` 重构为通用 `_ensure_field_on_collection(field_spec)`，
  `field_spec` 是字典：
  ```python
  field_spec = {
      "name": "customer_tag_kwd",
      "dtype": DataType.ARRAY,
      "element_type": DataType.VARCHAR,
      "max_capacity": 50,
      "max_length": 128,
      "nullable": True,
      "default_value": [],   # 老 chunk 默认空数组（仅 ≥2.5 生效）
      "scalar_index": "INVERTED",
  }
  ```
  ext_json / customer_tag_kwd 各自调用一次。
- **进程间互斥（修复 BLOCKER #8）**：多 task_executor 进程并发首次访问老
  collection 时都会触发 `add_collection_field` RPC；pymilvus 不保证幂等。
  在 `_ensure_field_on_collection` 入口加 advisory lock（基于 Redis
  `SET NX EX 30`，key=`milvus:ensure_field:{collection}:{field}`），
  拿不到锁的进程跳过 RPC 直接读缓存。Redis 不可用时降级为进程内
  threading.Lock（仍可避免单进程多 worker 重复 RPC）。
- **buildFilter（写入 expr 的位置）**：见 `rag/utils/milvus_sync.py` /
  `common/doc_store/milvus_conn.py` 中拼 expr 的代码，明确：
  - `customer_tag_kwd is None`（不传） → 不下推
  - `customer_tag_kwd == []`（空数组） → **不下推**（Milvus 2.4 没法表达），
    交给 §4.9 post-filter
  - `customer_tag_kwd` 非空 + collection has field → `array_contains_any(...)`
  - `customer_tag_kwd` 非空 + collection 缺字段 → 不下推，交给 post-filter

### P1 · 入库管道

#### 4.7 `rag/svr/task_executor.py` L301-326
- 当前 L305-306 把 `meta["tags"]` 写到 `doc["tag_kwd"]`。
- **改动 1**：紧跟其后，把 `meta["customer_tags"]` 写到 `doc["customer_tag_kwd"]`：
  ```python
  if meta and meta.get("customer_tags"):
      doc["customer_tag_kwd"] = meta["customer_tags"]
  else:
      # 强制写空数组（reviewer A BLOCKER #3 防 ES mapping 不落地）
      doc["customer_tag_kwd"] = []
  ```
  **关键**：**永远**给 chunk 写 `customer_tag_kwd` 字段（哪怕是 `[]`），
  让 ES dynamic template 把字段加进 mapping。否则首次部署后 ES 老 mapping
  没该字段，`must_not exists` 会命中全库（reviewer B BLOCKER #4）。
- **改动 2 — 降级 fallback（reviewer A nit#5）**：当 `meta` 里没有
  `customer_tags` 时，从 MySQL `Document.customer_tags` 列直接拉，与现有
  ext_tks 在 L317-325 的 fallback 块同形态：
  ```python
  if "customer_tag_kwd" not in doc:
      _, document = DocumentService.get_by_id(task["doc_id"])
      if document and document.customer_tags:
          doc["customer_tag_kwd"] = document.customer_tags
      else:
          doc["customer_tag_kwd"] = []
  ```
- **与 auto-tagging 不冲突**（reviewer A 已 PASS）：`doc_content_tagging`
  协程（L515-546）只重写 `tag_kwd` 和 `TAG_FLD`，不动 `customer_tag_kwd`，
  两条链路独立。无需加额外保护。

#### 4.8 `api/db/services/doc_metadata_service.py`
- 在 `get_document_metadata` / `batch_update_metadata` 等方法里把
  `customer_tags` 当作一阶字段处理（与 `tags` 同级 key）。
- 入库到向量库的 `tag_kwd`-标量索引补建逻辑（`milvus_sync.py` L141 注释提及）
  也要同步给 `customer_tag_kwd` 创建标量索引。

### P2 · 检索过滤（Python 闭环 + 给 Java 当参考实现）

#### 4.9 `rag/nlp/search.py`
- **L75-82**：`tag_kwd` 的「空数组 = NOT EXISTS」特殊语义。
- **改动**：紧跟其后再加一段对 `customer_tag_kwd` 的镜像处理：
  ```python
  if "customer_tag_kwd" in req and req["customer_tag_kwd"] is not None:
      condition["customer_tag_kwd"] = req["customer_tag_kwd"]
  ```
- **L113**：`_source` include 列表里追加 `customer_tag_kwd`（用于结果透传）。
- **L405-424**：`search` 主入口签名加 `customer_tag_kwd=None`，
  并把它装入 `condition` dict。
- **L514**：chunk return 字典里，把 `customer_tag_kwd` 透传出去（与 `tag_kwd` 并列）。
- **聚合接口（L600-632）**：`all_tags`、`all_tags_in_portion`、`tag_query` 这三个
  函数是为 **auto-tagging** 链路服务的，**customer_tags 不接入**，无需改动。
- **fusion 后置 post-filter**（针对 Milvus 2.4 老 collection 落地选项 A）。
  位置：fusion + 元数据补全（`getByIds`）之后、**rerank 之前**、分页之前。
  必须在 rerank 之前，否则 rerank 候选集和分页 size 都会被破坏（见
  Round 1 reviewer B BLOCKER #1）。

  **关键前置条件**：post-filter 依赖 chunk 上的 `customer_tag_kwd` 元数据。
  Milvus 单边召回的 chunk 字典里**没有这个 key**，必须先用 ES `getByIds` 把
  这批 chunk 的 customer_tag_kwd 补回来；ES 仍然缺字段（老 chunk 从未被写入过）
  的 chunk 则用 `Document.customer_tags` 回灌。

  ```python
  # 1) over-fetch：fusion 阶段 size *= K_OVERFETCH（默认 2，可配）
  #    到这里 ranks["chunks"] 已经做过 ES `getByIds` 元数据补全
  if customer_tag_kwd is not None:
      # 2) 兜底补全：仍缺 customer_tag_kwd key 的 chunk 走 doc.customer_tags 回灌
      missing = [c for c in ranks["chunks"] if "customer_tag_kwd" not in c]
      if missing:
          doc_ids = list({c["doc_id"] for c in missing})
          fallback = DocumentService.get_customer_tags_by_ids(doc_ids)  # {doc_id: [...]}
          for c in missing:
              c["customer_tag_kwd"] = fallback.get(c["doc_id"], [])

      # 3) 硬过滤
      need = set(customer_tag_kwd)
      if need:  # 多值 OR
          ranks["chunks"] = [
              c for c in ranks["chunks"]
              if set(c.get("customer_tag_kwd") or []) & need
          ]
      else:  # customer_tag_kwd == []：明确要找未打标
          ranks["chunks"] = [c for c in ranks["chunks"]
                             if not c.get("customer_tag_kwd")]

  # 4) post-filter 后再走 rerank → 阈值 → 分页（取前 page_size 个）
  ```

  **三个修订点**（对应 reviewer A BLOCKER #7、B BLOCKER #1/#3）：
  - **元数据补全 + 兜底**：先 ES `getByIds`（fusion 流程已有），再
    `DocumentService.get_customer_tags_by_ids` 兜 ES 仍然缺字段的情况，
    用 `"customer_tag_kwd" not in c`（**不是** `c.get(...) or []`）
    严格区分「字段缺失需兜底」vs「字段已知为空」。
  - **over-fetch**：在 `search` 入口处，如果 `customer_tag_kwd is not None`，
    把传给下层 doc store 的 `size` 乘以一个 K_OVERFETCH（默认 2，配置项
    `RETRIEVAL_CUSTOMER_TAGS_OVERFETCH`），post-filter 后再 `[:size]`。
    分页 page>1 同时配合（`offset` 也要乘）。
  - **顺序**：post-filter 必须放在 rerank 前。`SearchRetriever.search` 主入口
    L405-424 的执行序改成：fusion → getByIds 补全 → **post-filter** → rerank →
    阈值 → 分页。

#### 4.10 `rag/utils/es_conn.py`
- **L152-155**：ES 把 `tag_kwd=[]` 翻译为 `must_not exists` 的特殊处理。
- **改动 1**：把同样的分支扩展到 `customer_tag_kwd`，建议抽一个常量列表
  `EMPTY_LIST_AS_NOT_EXISTS = ("tag_kwd", "customer_tag_kwd")`，避免散落的硬编码。
- **改动 2（修复 BLOCKER #4 - ES partial update 写 [] 仍 exists=true）**：
  目前 `update_tags` 调 `dataStore.update(condition, {"tag_kwd": []}, ...)`
  partial update 写空数组后字段仍 `exists=true`，导致 `must_not exists`
  漏判「显式清空」的 chunk。
  修复：`ESConnection.update`（约 L290-340 一带）增加分支：
  ```python
  # 显式清空语义：值是 [] 时改为 painless script 删字段
  empty_clear_fields = {k: v for k, v in update_doc.items()
                        if k in ("tag_kwd", "customer_tag_kwd")
                        and isinstance(v, list) and len(v) == 0}
  for k in empty_clear_fields:
      update_doc.pop(k)
  if empty_clear_fields:
      script = "; ".join(f"ctx._source.remove('{k}')" for k in empty_clear_fields)
      # 用 update_by_query 走 script
      ...
  ```
  不影响非空更新路径。Infinity 端用 `UPDATE ... SET customer_tag_kwd = ''`
  即可（varchar 字段空串 + 现有 `IS NULL OR = '' OR = '[]'` 三联判定都能 match）。
- **改动 3（BLOCKER #3 - 老索引 mapping 缺字段时 must_not exists 命中全库）**：
  `ESConnection.search` 增加 mapping 自检：拼 `must_not exists` filter 时，
  先确认目标 index 的 mapping 包含该字段；不包含则**跳过该 filter** 并记 WARN
  日志（提示运维跑首次回写脚本，见 §六）。<br>
  实现可借助 `_cat/indices` + `_mapping` API，单 index 缓存 60s。

#### 4.11 `rag/utils/infinity_conn.py`
- 凡是按字段名做特殊处理 `tag_kwd` 的地方（filter 拼接、空数组语义），
  扩展到 `customer_tag_kwd`。

#### 4.12 `rag/utils/milvus_sync.py`
- **L189**：`_source` 拉取列表加 `customer_tag_kwd`。
- **L240**：写 Milvus 时 `"customer_tag_kwd": source.get("customer_tag_kwd", [])`。
- **L141 / L665** 的标量索引补建注释与 `--scalar-only` 模式：把
  `customer_tag_kwd` 加入需要建索引的字段集合。

### P3 · API 接口

#### 4.13 `api/apps/document_app.py`

| 当前接口 | 行号 | 新增改动 |
|---|---|---|
| `POST /document/upload` | L149-192 | form 字段新增 `customer_tags`（JSON 字符串数组），与 `tags` 同级。`FileService.upload_document(..., customer_tags=...)` 透传。 |
| `GET /document/list` 等带过滤的查询 | L371-462 | 入参 `customer_tags / has_empty_customer_tags / has_non_empty_customer_tags`，调 service 时同样传递。 |
| `POST /document/rm_by_tags` | L724-743 | **复用同一接口，新增可选参数 `field`**：**默认 `tags`** 必须显式 `req.get('field', 'tags')` 而**不能** `req.get('field')`（None 会破坏现有 caller）。同时 `_collect_doc_ids_for_tags`（L110）也加 `field` 参数，按值切换查 `Document.tags` 还是 `Document.customer_tags` 列、ES 过滤用 `tag_kwd` 还是 `customer_tag_kwd`。SDK / Java caller 三处入口都必须有这个 default。**不新增独立接口**（已与 zhouqs 确认 #1）。 |
| `POST /document/update_tags` | L1127-1212 | 镜像新增 `POST /document/update_customer_tags`。**关键**：内部不仅要 `DocumentService.update_by_id` 改 MySQL，还要更新 DocMetadata、写 ES `customer_tag_kwd`（参考 L1200-1209 那段 `dataStore.update`）。 |
| `POST /document/bulk_update_tags` | L1223+ | 镜像新增 `POST /document/bulk_update_customer_tags`，三种模式（set / add_customer_tags / remove_customer_tags）。**重要**：用户要求与 `bulk_update_tags` 完全一致。 |

#### 4.14 `api/apps/sdk/doc.py`、`api/apps/sdk/dataset.py`
- 暴露给外部的 SDK 接口，按 `document_app.py` 的对应接口同步加字段。

#### 4.15 `api/apps/restful_apis/milvus_sync_api.py`
- 如果有按 tag 触发同步的接口，平行加 customer_tags 入参。

### P4 · 检索语义（与 Java 对齐）

| 语义 | 现有 `tag_kwd` | 新 `customer_tag_kwd` | 备注 |
|---|---|---|---|
| 多值过滤 | IN / OR（terms / array_contains_any） | **同** | 用户需求 #3 |
| 空数组 `[]` | NOT EXISTS（即「未打标」） | **同** | 保持镜像，Java 须复刻 |
| 不传 / null | 不参与过滤 | **同** | |
| 与 `tag_kwd` 组合 | — | **AND**：`tag_kwd ∈ X AND customer_tag_kwd ∈ Y` | 两个独立 filter 子句 |
| 参与 rerank（`tag_feas`） | 是 | **否**（本期不接 rank features） | 客户标签纯硬过滤 |

### P5 · 前端（先列清单，UI 实现细节后续再单独开 ticket）

- 类型：`web/src/interfaces/database/knowledge.ts` 等加 `customer_tags: string[]`。
- 服务：`web/src/services/knowledge-service.ts` 新增 `documentUpdateCustomerTags`、
  `documentBulkUpdateCustomerTags` 两个调用。
- 组件：
  - `web/src/pages/dataset/dataset/edit-tags-modal/` → 仿写 `edit-customer-tags-modal/`。
  - `web/src/pages/dataset/dataset/bulk-edit-tags-modal/` → 仿写
    `bulk-edit-customer-tags-modal/`。
  - 文档列表页表格里 `tags` 列旁边并排展示 `customer_tags` 列。
  - 检索测试页过滤面板加 `customer_tags` 输入。
- 上传弹窗：把 `customer_tags` 字段并排展示，提交时序列化为 JSON 数组字符串
  与 `tags` 一致。

### P6 · SDK 与文档

- `sdk/python/`：新增检索/更新 customer_tags 的方法。
- `api/http_api*.md`：补充新接口和过滤参数。

---

## 五、自动迁移机制（零人工 SQL）

> 目标：**新部署、老环境升级、混部异构**全部走同一个代码路径。  
> 任何一个层在启动 / 首次写入时**自检 → 缺字段就加 → 老数据走 default**，  
> **永远不能因为缺字段抛 500**。这一节是落地约束，不是 wishlist。

### 5.1 MySQL — 启动时幂等 `migrate_db()`

| 入口 | 文件 | 行号 | 行为 |
|---|---|---|---|
| 自动调用 | `api/db/db_models.py` `init_database_tables` | L696 | 每次进程启动都调一次 |
| 幂等加列 | `alter_db_add_column(migrator, table, col, type)` | L1340-1357 | 当前只 catch `OperationalError(1060)` |

**新增项目**（追加到 L1486 后的列表）：
```python
alter_db_add_column(migrator, "document", "customer_tags",
                    ListField(default=[], help_text="customer-edited tags"))
```

**修复 BLOCKER #7 — `alter_db_add_column` catch 列表扩展**：

reviewer A 指出多 task_executor 进程并发跑 `migrate_db()` 时除了 `1060`
还会触发 `1205`（metadata lock wait timeout）、`1213`（DDL conflict）、
`1054`（unknown column 偶发）等错误。修复：

```python
def alter_db_add_column(migrator, table_name, column_name, column_type):
    error_codes_skip = [1060, 1054, 1050]  # Duplicate column / Unknown column / Table exists
    error_codes_retry = [1205, 1213, 1689]  # lock wait / deadlock / advisory busy
    for attempt in range(3):
        try:
            migrate(migrator.add_column(table_name, column_name, column_type))
            return
        except OperationalError as ex:
            code = ex.args[0] if ex.args else 0
            if code in error_codes_skip:
                return  # 列已存在，正常路径
            if code in error_codes_retry and attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            logging.critical(f"... add column {column_name}: {ex}")
            return
```

**进程间互斥（推荐）**：在 `migrate_db()` 入口加 MySQL advisory lock：
```python
DB.execute_sql("SELECT GET_LOCK('ragflow_migrate_db', 30) AS got").fetchall()
try:
    # 现有 migrate_db 函数体
finally:
    DB.execute_sql("SELECT RELEASE_LOCK('ragflow_migrate_db')").fetchall()
```
保证多进程串行跑 `ALTER TABLE`，零 DDL 冲突。

**修复 BLOCKER #10 — ListField default=[] 在 ALTER 时不写 SQL DEFAULT**：

peewee `migrator.add_column(..., ListField(default=[]))` 实际生成的 SQL 是
`ALTER TABLE document ADD COLUMN customer_tags LONGTEXT`，**不带 DEFAULT**
（MySQL LONGTEXT 不支持 DEFAULT 字面量）。老行 `customer_tags` 列 = NULL，
`ListField.python_value(None)` 走 `json_loads(None)` 抛 TypeError。

修复（**双重保险**）：

1. **alter 后跑一次回填**（在 `migrate_db()` 里 alter 之后立即执行）：
   ```python
   alter_db_add_column(migrator, "document", "customer_tags", ListField(...))
   try:
       DB.execute_sql(
           "UPDATE document SET customer_tags='[]' WHERE customer_tags IS NULL"
       )
   except Exception as e:
       logging.warning(f"backfill customer_tags NULL→[]: {e}")
   ```

2. **`JSONField.python_value`（L88-92）兜底 None**（建议同时改，避免后续
   新加字段重蹈覆辙）：
   ```python
   def python_value(self, value):
       if not value:  # None / "" / 0 都返回 default
           return self.default_value
       return json_loads(value, ...)
   ```
   → 实际上看 `db_models.py` L90-91 已经是 `if not value: return self.default_value`，
   `not None` 为 True，**已经兼容 NULL**。reviewer A 的 BLOCKER #10 在 RAGFlow
   现状下已被吞掉，仍建议做回填（双保险 + 让 SQL 直接 SELECT 时拿到 `'[]'`
   而非 NULL，对 Java 直读 MySQL 友好）。

**部署路径**：
- **新库**：`init_database_tables` 走 `obj.create_table(safe=True)`，直接建出。
- **老库**：advisory lock 保护下串行 ALTER + 回填 NULL → `[]`，幂等。
- **CI / docker 一键部署**：无差异，没有「先改 SQL 再起 app」的人工步骤。

### 5.2 Elasticsearch — Dynamic Template

| 配置 | 文件 | 行号 | 行为 |
|---|---|---|---|
| 通配 | `conf/mapping.json` | L93-101 | `^.*_(kwd|id|ids|uid|uids)|uid$` → `keyword` + `similarity: boolean` |

**部署路径**：
- 第一次写入 `customer_tag_kwd` 字段时 ES 自动扩 mapping。
- 老索引、新索引、混部 —— 全部零配置。**Java 侧也同样收益**，
  因为 Java 直连 ES 写入 `customer_tag_kwd` 时同样命中 dynamic template。

### 5.3 Infinity — 启动时 `add_columns` 幂等对齐

| 入口 | 文件 | 行号 | 行为 |
|---|---|---|---|
| schema 对齐 | `common/doc_store/infinity_conn_base.py` | L88-96 | `is_new_column = field_name not in column_names` → `inf_table.add_columns({...})` + `assert res.error_code == OK` |
| 索引补建 | 同上 | L98-128 | 全文索引 + 二级索引 `ConflictType.Ignore` |

**新增项目**：把 `customer_tag_kwd` 加到 `conf/infinity_mapping.json`。

**修复 BLOCKER #9 — `add_columns` 没用 `ConflictType.Ignore`，多 worker 并发崩溃**：

reviewer A 指出 L94 `assert res.error_code == infinity.ErrorCode.OK` 在多
task_executor 并发同时调 `_create_table_or_align_columns` 时必然一个成功
一个 assert 崩进程。修复：

```python
# 原代码：
res = inf_table.add_columns({field_name: field_info})
assert res.error_code == infinity.ErrorCode.OK

# 改为：
try:
    res = inf_table.add_columns({field_name: field_info})
    if res.error_code == infinity.ErrorCode.OK:
        self.logger.info(f"INFINITY added column to {table_name}: {field_name}")
    elif "already exists" in str(res.error_msg).lower() or \
         res.error_code in (DUPLICATE_COLUMN_NAME,):
        self.logger.debug(f"INFINITY column {field_name} already exists, skip")
    else:
        self.logger.warning(f"INFINITY add_columns({field_name}) returned {res.error_code}: {res.error_msg}")
except Exception as e:
    # 并发场景下另一进程已加成功的 race window
    if "already exists" in str(e).lower():
        self.logger.debug(f"INFINITY column {field_name} race-add by peer, skip")
    else:
        raise
```

**注意**：`infinity-sdk` 实际错误码常量名以现网版本为准，落地时 `grep`
`DUPLICATE_COLUMN_NAME` 或 `ALREADY_EXISTS` 取值。

**Infinity 空数组实测（reviewer A nit#1 + nit#3）**：

`varchar default=""` 字段在 Infinity 实际写空数组时存的是 `""` 还是 `"[]"`，
方案落地前必须实测。建议在 `tests/test_infinity_empty_array.py` 加：
```python
def test_customer_tag_kwd_empty_array_storage():
    table.insert([{"id": "t1", "customer_tag_kwd": []}])
    rows = table.search().output(["customer_tag_kwd"]).to_pl()
    # 期望命中 IS NULL OR = '' OR = '[]' 三联条件之一
```
确认实际值后在 `equivalent_condition_to_str` 三联判定的注释里写明。

**部署路径**：
- 新表：`create_table` 时整套字段一起建。
- 老表：下一次 `_create_table_or_align_columns` 调用就把缺字段补上 +
  建 `ft_customer_tag_kwd_whitespace_#` 全文索引。
- **多 worker 并发**：上述 try/except 兜底 + 现有 `ConflictType.Ignore`
  双重保护，任意 race 不挂进程。

### 5.4 Milvus — `add_collection_field` 在线扩字段

| 入口 | 文件 | 行号 | 行为 |
|---|---|---|---|
| 单 collection 补字段 | `common/doc_store/milvus_conn.py` `_ensure_ext_field_on_collection` | L195-275 | 仿照 `ext_json` 的「调用 `client.add_collection_field` + 容错降级」模式 |
| 标量索引补建 | `ensure_scalar_indexes` | L391-440 | 跳过 schema 没有的字段，避免老 Milvus 整流程挂掉 |

**新增项目**：把 `_ensure_ext_field_on_collection` 抽成通用函数
`_ensure_field_on_collection(name, dtype, **kwargs)`，**同时**给
`ext_json` 和 `customer_tag_kwd` 各跑一次 ensure。

**部署路径**：
- 新 collection：`ensure_collection` L342-353 直接含 `customer_tag_kwd` 字段。
- 老 collection（Milvus ≥2.5）：`ensure_collection` L337 调通用 ensure，
  `client.add_collection_field(name="customer_tag_kwd", data_type=ARRAY,
  element_type=VARCHAR, nullable=True, default_value=[], max_capacity=50)`，
  老 chunk 落 `[]`。
- 老 collection（Milvus <2.5）：`UNIMPLEMENTED` → `_ext_field_unsupported` 等价缓存
  → insert 路径**自动跳过 customer_tag_kwd 字段**，**不阻塞主流程**，
  也不会写「少字段异常」到日志告警。
- `_scalar_index_params()` L381 增加 `customer_tag_kwd: INVERTED`，
  老 collection 通过 `ensure_scalar_indexes` 补；schema 还没补字段的会被 L412-414
  自动跳过 —— 跟现在 `ext_json` 的处理完全同形态。

### 5.5 写入端兼容降级（与上述四层呼应）

| 操作 | 容错策略 |
|---|---|
| MySQL `customer_tags` 列不存在 | 不可能（启动时 `migrate_db` 已确保），但若真不存在，model 拿到 `AttributeError` 时降级到不写该字段 |
| ES 写入 `customer_tag_kwd` | dynamic template 总是成功，不需降级 |
| Infinity 写入 | `_create_table_or_align_columns` 内部会 ensure 字段；如果失败要在写入函数里 catch `unknown column` 再 retry 一次 ensure |
| Milvus 写入 | 仿照现有 `insert()` 对 `ext_json` 的兼容分支：先 `field_names = {f.name for f in collection.schema.fields}`，缺 `customer_tag_kwd` 就 skip |

**测试矩阵**（部署兼容性）：
| 场景 | 期望 |
|---|---|
| 全新部署（空库） | 字段全有，写入读取正常 |
| Python 新版 + ES 老索引 + Milvus 2.5+ 老 collection | 自动加字段，主流程零影响 |
| Python 新版 + Milvus 2.4 老 collection | 写入 skip `customer_tag_kwd`，**ES 单边过滤仍可用**，无 500 |
| Python 老版（没字段） + Java 新版 | Java 读不到字段时降级到「无该字段过滤」，不报错 |
| Python 新版 + Java 老版 | Java 不传 `customer_tags`，零影响 |

---

## 六、首次部署 / 升级回写 ES mapping（修复 BLOCKER #3）

**问题**：customer_tag_kwd 是新字段，老 chunk 从未写过 → ES 索引 mapping 里
**没有该字段** → `must_not exists` filter 在该索引上**命中索引下所有 doc**
（`index.query.parse.allow_unmapped_fields` 默认 true 时 `exists` 永远为
false，`must_not exists` 永远为 true）。性能炸 + 语义错。

**解决（reviewer A BLOCKER #3、reviewer B BLOCKER #4 双方共识）**：

升级首启时跑一次**全租户、全 chunk 索引的批量写**，把 `customer_tag_kwd=[]`
默认值写进所有现有 chunk，强制 ES dynamic template 把字段加进 mapping。

### 6.1 一次性回写脚本

新增 `api/utils/scripts/backfill_customer_tag_kwd.py`：

```python
"""
首次部署 customer_tags 后跑一次，把所有 chunk 索引的 customer_tag_kwd 默认 []
写入。强制 ES dynamic template 落 mapping，让 must_not exists 正确工作。

幂等：已有 customer_tag_kwd 字段的 chunk 跳过（painless script if absent）。
单进程跑，不需要并发。
"""
from common import settings
from rag.nlp import search
from api.db.services.user_service import TenantService

INDEX_NAME = lambda tid: search.index_name(tid)

def run():
    tenants = TenantService.get_all_tenants()
    for t in tenants:
        idx = INDEX_NAME(t.id)
        if not settings.docStoreConn.index_exist(idx, ""):
            continue
        # ES 端：用 painless _update_by_query
        script = "if (ctx._source.customer_tag_kwd == null) { ctx._source.customer_tag_kwd = []; }"
        settings.docStoreConn.update_by_query_script(idx, script)
        # Infinity 端：UPDATE table SET customer_tag_kwd = '' WHERE customer_tag_kwd IS NULL
        # （已在 add_columns 自动对齐里做了 default=""，不需要回写）

if __name__ == "__main__":
    run()
```

### 6.2 触发时机

| 部署方式 | 触发方式 |
|---|---|
| Docker compose 升级 | 在 `docker/launch_backend_service.sh` 里加一段 `python -m api.utils.scripts.backfill_customer_tag_kwd \|\| true`（失败不阻塞主进程，重启后自动重跑） |
| 二进制部署 | 升级时在 README 加一行 `python -m api.utils.scripts.backfill_customer_tag_kwd` |
| Kubernetes | 单独 Job：`kubectl create job ... --image ragflow:nightly --command python -m api.utils.scripts.backfill_customer_tag_kwd` |

### 6.3 防御层：写入侧总是带 default 空数组

§4.7 task_executor 的改动 1 已经保证「**所有新写入的 chunk 永远带
`customer_tag_kwd` 字段（哪怕值是 `[]`）**」。这是第二道保险：即使运维没跑
回写脚本，新写入的 chunk 也会让 mapping 自然落地（每个索引第一次写入新 chunk
时即生效）。

### 6.4 ES 侧 mapping 自检兜底（最后一道防线）

§4.10 改动 3 已经规定 `ESConnection.search` 在拼 `must_not exists` 时
先检查 mapping 包含该字段，不包含则跳过 filter 并 WARN。这样即使前两道
都失败，也只会让 `customer_tags=[]` 退化为「不参与过滤」，不会触发全库扫描。

### 6.5 Infinity / Milvus 不需要专门回写

- **Infinity**：`add_columns` 自动对齐时带 `default=""`（mapping 里写）
  老行直接落空字符串，三联判定 `IS NULL OR = '' OR = '[]'` 兼容。
- **Milvus**：现网 v2.4 不支持 `array_length()` + `add_collection_field`，
  customer_tag_kwd 在 Milvus 路径上 NOT EXISTS 语义本来就不下推，
  全靠 fusion 后置 post-filter（§4.9）兜底。无需回写。

---

## 七、上传接口字段示例

复用现有上传链路，与 `tags` 字段同级（用户提供的 curl 已示意）：

```http
POST /v1/document/upload
Content-Type: multipart/form-data; boundary=---boundary

------boundary
Content-Disposition: form-data; name="kb_id"

d628f0c2451f11f19a72d7959e6cab27
------boundary
Content-Disposition: form-data; name="tags"

["产品文档"]
------boundary
Content-Disposition: form-data; name="customer_tags"

["客户A","重要"]
------boundary
Content-Disposition: form-data; name="file"; filename="xxx.md"
Content-Type: text/markdown

…file bytes…
------boundary--
```

后端解析逻辑（`document_app.py` L149-155）需要镜像加：

```python
customer_tags_str = form.get("customer_tags", "[]")
try:
    customer_tags = json.loads(customer_tags_str)
except Exception as e:
    logging.error(f"Failed to parse customer_tags: {e}")
    customer_tags = []
```

---

## 八、新增 / 修改接口签名汇总

| Method | Path | 描述 |
|---|---|---|
| POST | `/v1/document/update_customer_tags` | 单文档客户标签全量替换。Body: `{doc_id, customer_tags: [...]}` |
| POST | `/v1/document/bulk_update_customer_tags` | 批量。Body: `{doc_ids: [...], customer_tags?, add_customer_tags?, remove_customer_tags?}` |
| POST | `/v1/document/rm_by_tags` | **不新增**，给现接口加可选 `field=tags|customer_tags`（默认 `tags`） |
| POST | `/v1/document/upload`（修改） | form 新增 `customer_tags` 字段 |
| POST | `/v1/retrieval`（修改） | body 新增 `customer_tags: List[str]` 过滤入参 |
| POST | `/v1/chunk/retrieval_test`（修改） | 同上 |
| GET | `/v1/document/list`（修改） | query 新增 `customer_tags` / `has_empty_customer_tags` / `has_non_empty_customer_tags` |

---

## 九、向后兼容与风险

1. **老索引兼容**：ES 走 dynamic template + §六首次回写；Infinity 走 add_columns
   自动对齐；Milvus v2.4.12 老 collection 不能在线扩字段，customer_tag_kwd 路径
   靠 ES 主过滤 + fusion 后置 post-filter 兜底（§4.9）。
2. **检索过滤兼容**：所有新过滤字段「不传 / null = 不参与过滤」，老调用方零影响。
3. **空数组语义**：`customer_tag_kwd: []` = 「过滤未打客户标签的文档」，
   与 `tag_kwd` 一致；Java 那边必须遵守同样语义。
4. **双写一致性 — 与现有 tags 完全一致（zhouqs 已确认）**：

   实测 `update_tags` 接口（`document_app.py` L1127-1220）的现状：
   - **MySQL UPDATE 在 try 外**（L1144），失败 raise 走 server_error_response
   - **DocMetadata 写失败只 `logging.error`**（L1193-1194），不影响接口返回
   - **chunk `tag_kwd` 写 ES 失败只 `logging.error`**（L1211-1212），不影响接口返回
   - **Milvus 同步是 best-effort 异步**（L1214-1216 `submit_milvus_tag_sync`），
     仅在 ES 成功时触发，失败也只 log
   - **接口在 ES/Milvus 失败时仍然返回 `data=True`**（L1218）

   `update_customer_tags` **完全镜像该口径**：MySQL 强制成功，ES / Milvus
   失败只 log，接口照样返回 200。**不引入新的补偿 / 重试 / needs_resync 机制**。
   理由：与现有 tags 语义对齐，业务侧零认知差，运维上也不增加新组件。
5. **删除文档**：现有 `rm` 流程会顺带清掉 chunk 上的 `tag_kwd`/`customer_tag_kwd`，
   不用单独处理。
6. **AutoTagging 不接**：明确地不在 `task_executor.doc_content_tagging` 里读
   `customer_tag_kwd`，避免被 LLM 改写。reviewer A 已确认两条链路独立。
7. **rm_by_tags 默认 `field='tags'`**：`document_app.py` 入口、
   `_collect_doc_ids_for_tags`、SDK、Java caller 三处都必须用
   `req.get('field', 'tags')`（**不能** `req.get('field')`），保持现有调用方
   不传 field 时行为完全不变。

---

## 十、测试用例

### 10.1 单元 / 集成
- 单文档 set / add / remove，三种模式 MySQL + ES 一致性（包括 ES partial update
  写 `[]` 时正确删字段，**不**留 exists=true）。
- 上传时 `customer_tags=["A","B"]` → 解析后 chunk 全部带 `customer_tag_kwd=["A","B"]`。
- 上传时**未**传 `customer_tags` → chunk 仍带 `customer_tag_kwd=[]`（兜底默认值，§4.7）。
- 检索过滤：
  - `tags=["X"]` 单独 → 命中预期。
  - `customer_tags=["A"]` 单独 → 命中预期。
  - 两者并用 → AND 命中。
  - `customer_tags=[]` → 仅返回未打客户标签的 chunk。
- **fixture（reviewer B nit#5）**：100 个 doc，其中 20 doc 走过
  `update_customer_tags` 接口写过 customer_tags，80 doc 没动过。
  - `customer_tags=["A"]`：仅返回 20 doc 中标 A 的 chunk
  - `customer_tags=[]`：返回 80 doc 全部 chunk **+** 20 doc 中明确清空过的 chunk
  - 不传：返回所有 100 doc
- bulk_update 同时操作 100 个 doc，事务边界正确（部分失败按现有 tags 口径
  返回部分成功，详见 §九.4 双写口径）。

### 10.2 双写一致性（重点）
- Python 写入后用 `mcp__mysql-234__mysql_query` 直接读 MySQL `customer_tags`、
  用 ES API `_search` 查 `customer_tag_kwd`、用 Milvus `query` 查 `customer_tag_kwd`，
  三处结果一致。
- 进一步：让 Java（maxkb4j）按 spec 文档实现后，跑一次 ↔ Python 检索结果的对账。

### 10.3 性能
- ES：`customer_tag_kwd` 是 keyword + boolean similarity，filter 阶段不算分，
  对 latency 几乎无影响；可加一个 50 万 chunk + 1k 标签维度的 benchmark。
- Milvus：`array_contains_any` 在标量索引存在时走索引扫描，需要确认 schema 创建时
  对 `customer_tag_kwd` 加了 INVERTED 标量索引（与 `tag_kwd` 配置一致）。

---

## 十一、推进顺序建议

1. （0.5d）db_models + 迁移 + Infinity mapping + Milvus schema 准备好。
2. （0.5d）`task_executor` + `doc_metadata_service` 写入侧打通。
3. （0.5d）`search.py` + `es_conn.py` + `infinity_conn.py` 检索侧打通；
   写 pytest 跑通 `customer_tags=[]` 与多值过滤。
4. （1d）`document_app.py` 五个接口（upload / update / bulk_update / list / rm_by）。
5. （0.5d）`milvus_sync.py` 双写打通 + 老集合迁移脚本。
6. （0.5d）SDK + http API 文档更新。
7. （并行）前端 modal & 列展示。
8. **同步推进 Java 侧**（见 `customer-tags-java-retrieval-spec.md`）。

---

## 十二、已确认事项 & Milvus 2.4 应对

### 已确认（2026-05-09 与 zhouqs）
- `rm_by_customer_tags`：**不新增**，合并进 `rm_by_tags` 加可选 `field` 参数。
- 前端：customer_tags 列只用字段名区分，**不做颜色 / icon 差异**。
- 现网 Milvus 实际版本：`milvusdb/milvus:v2.4.12`（容器 `ragflow-milvus`，
  `0.0.0.0:29530`）。**不支持 `add_collection_field`** + **不支持 `array_length()`**
  expr（≥2.5 才有）。
- **首次部署/升级回写 ES `customer_tag_kwd=[]`**：接受（§六）。
- **Java schemaCache TTL**：60s，与 maxkb4j 现有 collectionExistsCache 一致。
- **双写一致性**：与现有 `update_tags` 完全一致（MySQL 强制 / ES Milvus
  best-effort + log），不引入新补偿机制。

### Milvus 2.4 的 customer_tag_kwd 落地（必读）

`_ensure_field_on_collection()` 调用 `client.add_collection_field` 时
2.4 会回 `UNIMPLEMENTED`，命中 `_ext_field_unsupported` 缓存后**永不再扩字段**。
这意味着：

| collection 类型 | 是否有 `customer_tag_kwd` 字段 | 写入路径 | 检索路径 |
|---|---|---|---|
| 全新部署后创建的 | ✅ 有 | 正常写入 | 正常 expr 过滤 |
| Milvus 2.4 老 collection | ❌ 没有 | `insert()` 路径自动跳过该字段（与 ext_json 同样的兼容分支） | 不参与 Milvus expr，**靠 ES 单边过滤兜底** |

**老 collection 三个落地选项（按推荐度排序）**：

#### 选项 A（推荐 · 默认采用）：靠 ES 兜底，Milvus 不过滤
- **改动量**：零（沿用本方案现有的 fallback 逻辑）。
- **行为**：检索时 fusion → ES 那一路用 `customer_tag_kwd` 过滤了，
  Milvus 那一路把所有候选 chunk 都召回；fusion 阶段做 RRF 融合时，
  Milvus 单独召回但 ES 没召回的 chunk **rank 较低**，但仍可能进入 top-K。
- **风险**：极少数情况下 Milvus 单边召回的 chunk 跑到结果里 ——
  对客户标签做硬过滤的语义会被打破。
- **缓解**：在 fusion 后做一次「应用层硬过滤」，若 chunk 元数据里
  `customer_tag_kwd` 不命中入参，**剔除**。改在 `rag/nlp/search.py`
  的 fusion 后置步骤里加，零侵入。Java 侧 `DirectSearchService` 也加同样
  的 post-filter。
- **评估**：推荐采用。语义正确性靠 post-filter 保证，性能影响可忽略。

#### 选项 B：升级 Milvus 到 2.5（最干净，但有运维成本）
- **改动**：`docker-compose-qh.yml` 把 milvus image 换成
  `milvusdb/milvus:v2.5.x`，重启即可。
- **风险**：2.4 → 2.5 需要看官方 release notes 是否有 breaking change，
  数据是否兼容（一般兼容）。建议在测试环境跑一遍 RAGFlow 全链路再上线。
- **采纳条件**：能接受一次 Milvus 升级窗口。

#### 选项 C：重建老 collection
- **改动**：在升级窗口期 drop 老 collection，让 RAGFlow 启动时
  `ensure_collection` 重新建（含 `customer_tag_kwd`），然后 `milvus_sync`
  全量从 ES 回灌。
- **风险**：数据量越大耗时越长；窗口期搜索能力受限。
- **采纳条件**：数据量可控（< 1000 万 chunk）+ 有维护窗口。

### 建议

**默认走选项 A** + 实现 fusion 后置 post-filter，零运维成本，
语义正确，Milvus 2.4 集群不需要任何额外操作。
若后续业务上 customer_tags 命中率高、或者准备升级 Milvus 顺道做选项 B，
本方案中所有 Milvus schema 相关代码（含 `_scalar_index_params` 的
`customer_tag_kwd: INVERTED`）保留不动，2.5 升级后自然生效。

---

## 十三、实施待办清单（Santa Round 2 复审遗留）

> Round 1 的 13 条业务设计 BLOCKER 已经在本方案 §4-§九 全部修复。
> 本节是 Round 2 复审暴露的**源码级实施细节** —— 写代码时一边查源码一边补，
> 每条带 file:line 锚点和验证方法。**实施每完成一条勾掉一个**。

### 13.1 入库管道（P0）

- [ ] **`task_executor.py` chunk 写入路径不全**
  - 现状：`rag/svr/task_executor.py` L301-326 是主路径，但 raptor (L847-866)
    和 graphrag (`rag/graphrag/general/index.py` L450/L578) 自建 doc dict
    **不会**走 §4.7 改动 1 的默认值分支
  - 改动：抽 helper `_apply_default_keyword_fields(doc)` 注入
    `customer_tag_kwd=[]`（含未来其他默认值），在以下三处统一调用：
    主路径 L320 一带 / raptor doc 字典构造点 / graphrag chunk 写入点
  - 验证：`grep -rn 'tag_kwd' rag/svr rag/graphrag` 检查每处 chunk 入库
    都过 helper

- [ ] **`DocumentService.get_customer_tags_by_ids` 不存在**
  - 现状：`api/db/services/document_service.py` 无此方法
  - 改动：新增 `@classmethod get_customer_tags_by_ids(cls, ids: list) -> dict[str, list[str]]`，
    内部 `Document.select(Document.id, Document.customer_tags).where(Document.id.in_(ids))`
    + JSON 解析（ListField 已自动 json_loads，直接拿到 List）
  - 验证：单测 `test_document_service::test_get_customer_tags_by_ids`

- [ ] **回写脚本 `TenantService.get_all_tenants()` 不存在**
  - 现状：`api/db/services/user_service.py` 没有此方法（只有
    UserService / UserTenantService）
  - 改动：方案 §6.1 改为：
    ```python
    from api.db.services.knowledgebase_service import KnowledgebaseService
    tenants = {kb.tenant_id for kb in KnowledgebaseService.model.select()}
    for tid in tenants:
        idx = search.index_name(tid); ...
    ```
  - 验证：本地 dry run 跑一遍，检查 INFO 日志里枚举到的 tenant 数与 KB 表对得上

### 13.2 ES / Infinity / Milvus 实现细节（P0）

- [ ] **ES update 写 [] 改单文档路径**
  - 现状：方案 §4.10 改动 2 写的是 update_by_query + script，**异步**且需要
    `refresh=wait_for`，紧随的 search 可能读旧
  - 改动：改成 `self.es.update(index, id, script={'source': "ctx._source.remove('customer_tag_kwd')"}, refresh='wait_for')`
    单文档同步路径。参考 `rag/utils/es_conn.py` L328 现有 `feas` 字段
    painless 删除分支
  - 验证：`update_customer_tags(tags=[])` 写完立刻 `_search must_not exists`
    应该命中该 doc

- [ ] **ES mapping 自检 + thundering herd**
  - 现状：方案 §4.10 改动 3 只说 60s 缓存，没给实现
  - 改动：抽公共类 `MappingFieldCache`（per-index），用
    `cachetools.TTLCache(maxsize=128, ttl=60)` + `threading.Lock` 防边界并发
    RPC；拉失败时 fallback 为「下推 + 让 §4.9 post-filter 兜底」（**不是**
    「跳过 + 兜底」，避免脏 cache 把正常 mapping 也跳过）
  - 验证：单测模拟 60s TTL 失效 + 10 线程并发，确认 RPC 只调用一次

- [ ] **Infinity 错误码常量虚构**
  - 现状：方案 §5.3 用了 `DUPLICATE_COLUMN_NAME` 这个**未导入**常量
  - 改动：落地前先 `python -c "import infinity; print([x for x in dir(infinity.ErrorCode) if 'DUP' in x.upper() or 'EXIST' in x.upper()])"`
    把实际常量名钉进代码 + 注释；同时保留字符串 fallback `"already exists" in str(e).lower()`
  - 验证：`pytest tests/test_infinity_conn.py::test_add_columns_idempotent`
    模拟并发同时 add_columns

- [ ] **`_collect_doc_ids_for_tags` field 切换的具体签名**
  - 现状：方案 §4.13 表格只说「按值切换」
  - 改动：函数签名改为
    `_collect_doc_ids_for_tags(tenant_id, kb_id, tag_values, field='tags')`，
    内部 `column = Document.tags if field == 'tags' else Document.customer_tags`
    + ES 端 condition key 也按 field 切换
  - 验证：`pytest tests/test_document_app.py::test_rm_by_tags_field_switch`

### 13.3 迁移 / 部署（P1）

- [ ] **OceanBase GET_LOCK 跨节点不互斥**
  - 现状：方案 §5.1 advisory lock 在 OB 多 server 起 RAGFlow 时无效
  - 改动：检测 `settings.DATABASE_TYPE`：MySQL 用 `GET_LOCK` 路径；
    OB 用 Redis SETNX（key=`ragflow:migrate_lock`, EX=60）替代
  - 验证：方案文档明确「OB 部署时确保 migrate 阶段单节点起，全部启完再扩容」

- [ ] **删除大表 UPDATE 回填**
  - 现状：方案 §5.1 BLOCKER #10 用了"alter 后跑 UPDATE 把 NULL 回填 []"
  - 改动：**整段删除**。reviewer 实测 `JSONField.python_value` (L88-92)
    `if not value: return self.default_value` 已天然兼容 NULL；
    回填多余且大表锁表风险高
  - 验证：构造一行 `customer_tags=NULL` 的 document，确认 model 读出
    `[]` 不抛异常

- [ ] **回写脚本失败硬告警**
  - 现状：`docker/launch_backend_service.sh` 计划用 `... || true` 吞失败
  - 改动：改成 `... || (echo "[CRITICAL] backfill_customer_tag_kwd failed; ES mapping may not land for old indexes" >&2; true)`，
    并在脚本里写一行 `redis-cli SET ragflow:backfill:customer_tag_kwd:status=failed`
    供监控告警；启动**继续**不阻塞（保持现有口径），但运维能感知到
  - 验证：手工模拟回写脚本 ImportError，确认 stderr 出现 [CRITICAL]
    + Redis flag 设置

### 13.4 前端 / SDK / 测试 fixture（P2）

- [ ] **测试 fixture 拆分明确**
  - 现状：§10.1 fixture「20 doc 走过 update_customer_tags」语义不清
  - 改动：拆成三类：a) 5 doc 写过非空 `["A"]` / b) 5 doc 写过 `["B"]` /
    c) 10 doc 显式清空过（写 `[]` 走 ES script 删字段），写明每类预期命中
    数字
  - 验证：跑 fixture 时断言每类计数

- [x] ~~**`EMPTY_LIST_AS_NOT_EXISTS` 常量位置**~~
  - **已落地**：`rag/utils/es_conn.py` L35-38 顶层定义（与现有 `tag_kwd` /
    `pagerank_fea` 等常量同位置惯例）。改放 `common/constants.py` 是 nit，
    现位置工作正常，不阻塞测试。

---

## 十四、实施进度（截至 2026-05-09 21:27）

> 本节由 claude (RAGFlow main_qh) 在每次落地一段代码后追加，便于跨 session
> 续接。**未提交到 git**，所有改动均在 `git status -- M` 状态。

### 14.1 已完成的 Step

#### Step 1 · DB schema（✅）
- `api/db/db_models.py:914` `Document` 加 `customer_tags = ListField(default=[], help_text="customer-edited tags", index=False)`
- `api/db/db_models.py:1551` `migrate_db()` 列表追加
  `alter_db_add_column(migrator, "document", "customer_tags", ListField(default=[], ...))`
- **未做**：`alter_db_add_column` 错误码扩展（保持现状最弱兼容，与全局
  19+ 个迁移项行为一致）；OB advisory lock。

#### Step 2 · 入库管道 task_executor（✅）
- `rag/svr/task_executor.py:301-336` 主路径强制写 `customer_tag_kwd` 默认 `[]`
  + MySQL `Document.customer_tags` 列 fallback。
- `rag/svr/task_executor.py:854` raptor 路径 doc dict 加 `customer_tag_kwd: []`。
- **未做**：graphrag community_report 路径不写（跨 doc 聚合，无单一 doc 客户
  标签语义；与现有 `tag_kwd` 在该路径上行为一致）。
- ⚠️ **遗留风险**（HIGH）：ES dynamic template 对**空数组 `[]` 不创建 mapping**
  —— 强制写 `[]` 让 mapping 落地的设计**实际可能失效**。需要测试 `customer_tags=[]`
  检索看是否命中全库；若中招，按 13.2 #5 加 mapping 自检兜底。

#### Step 3a · 检索过滤通路（✅）
- `rag/nlp/search.py`：`get_filters` for 循环 `("tag_kwd", "customer_tag_kwd")`；
  `_source` includes 加 `customer_tag_kwd`；`retrieval` 主入口签名 +
  req 字段 + chunk return 全套加 `customer_tag_kwd`。
- `rag/utils/es_conn.py:35-38` 抽常量 `EMPTY_LIST_AS_NOT_EXISTS = ("tag_kwd", "customer_tag_kwd")`；
  `must_not exists` 分支扩展为 `k in EMPTY_LIST_AS_NOT_EXISTS`。
- `conf/infinity_mapping.json` 加 `customer_tag_kwd` 字段定义。
- `common/doc_store/infinity_conn_base.py:180` `equivalent_condition_to_str`
  三联判定（`IS NULL OR = '' OR = '[]'`）扩展到 `customer_tag_kwd`。
- `rag/utils/ob_conn.py:67` OceanBase 列定义加 `customer_tag_kwd ARRAY(String(256))`。
- `api/apps/chunk_app.py:455-485, 552` `retrieval_test` 接口入参 `customer_tags`
  透传给 retriever。
- **未改**：`rag/utils/infinity_conn.py` L85-89（已有通用 fallback
  `elif field.endswith("_kwd")` 自动覆盖）。

#### Step 4 · 写入侧 HTTP 接口（✅）
- `api/apps/document_app.py`：抽 `_TAG_FIELD_MAP` + `_resolve_tag_field`
  helper；`_doc_ids_from_docstore_for_tag` / `_collect_doc_ids_for_tags`
  加 `chunk_field` 参数；`update_tags` / `bulk_update_tags` / `rm_by_tags`
  加 `field` 参数（默认 `'tags'`）；`upload` form 加 `customer_tags` 字段。
- `api/db/services/file_service.py:432, 500` `upload_document` 签名加
  `customer_tags` + 写入 `Document.customer_tags`。

#### Step 5 · Milvus 双写（✅）
- `common/doc_store/milvus_conn.py`：
  - L347 `ensure_collection` FieldSchema 加 `customer_tag_kwd`（Array<VarChar>，
    max_capacity=50）。
  - L389 `_scalar_index_params` 加 `customer_tag_kwd: INVERTED`。
  - L526 `insert()` 检测 `has_customer_tag_field` 并按 schema 字段顺序拼
    data 列表（兼容老 collection 缺字段）。
- `rag/utils/milvus_sync.py:189` ES `_source` 拉 `customer_tag_kwd`；
  `rag/utils/milvus_sync.py:241` 写 milvus 的 dict 加 `customer_tag_kwd`。
- ⚠️ **现网 Milvus v2.4.12 不会被 ensure 链路自动补字段**（不支持
  `add_collection_field`）。新建 collection 自动有，老 collection 永远没。
  Milvus 路径上 customer_tags 过滤完全靠 ES 单边 + post-filter（待办 13.2 #5）。

#### Step 6 · `/api/v1/milvus/verify` 三方比对（✅）
- `api/apps/restful_apis/milvus_sync_api.py`：
  - `_verify_mysql` 拉 `Document.customer_tags`。
  - `_verify_es` 聚合 `customer_tag_kwd_set` + `_source` 加该字段 + sample 透传。
  - `_verify_milvus` 聚合 + `customer_tag_kwd_field_present` 标记 + sample 透传。
  - `milvus_verify` 顶层 diff 加 `customer_tags` 子块（mirror tags_diff，含
    `milvus_field_present` 三态）。
  - 日志输出 `customer_tags_all_match` / `customer_tag_field_in_milvus`。

#### Step 7 · 前端按钮 + modal（✅）
- `web/src/interfaces/database/document.ts` `IDocumentInfo` 加
  `customer_tags?: string[]`。
- `web/src/pages/dataset/dataset/use-edit-document-tags/index.ts` 加 `field?:
  'tags' | 'customer_tags'` 参数；`field='customer_tags'` 时取
  `record.customer_tags`、API body 加 `field` 字段；导出 `TagFieldName` 类型。
- `web/src/pages/dataset/dataset/use-bulk-edit-tags/index.ts` 同上 field 参数化。
- `web/src/pages/dataset/dataset/edit-tags-modal/index.tsx` 加可选 `title` prop。
- `web/src/pages/dataset/dataset/bulk-edit-tags-modal/index.tsx` 加可选
  `titlePrefix` prop（自动按 set/add/remove 加后缀）。
- `web/src/pages/dataset/dataset/dataset-action-cell.tsx` 导出
  `UseEditDocumentCustomerTagsShowType`；行内动作加客户标签按钮（lucide
  `Tags` 图标 + tooltip "编辑客户标签"）。
- `web/src/pages/dataset/dataset/use-dataset-table-columns.tsx` 透传
  `showEditCustomerTagsModal`。
- `web/src/pages/dataset/dataset/dataset-table.tsx` 实例化第二个
  `useEditDocumentTags('customer_tags')` + 渲染第二个 `EditTagsModal`。
- `web/src/pages/dataset/dataset/use-bulk-operate-dataset.tsx` 实例化第二个
  `useBulkEditTags('customer_tags')` + 工具栏加"批量编辑客户标签"按钮。
- `web/src/pages/dataset/dataset/index.tsx` 渲染第二个 `BulkEditTagsModal`
  （titlePrefix="批量编辑客户标签"）。
- 兼容性：老 caller `field='tags'` 路径**完全不传 field 字段**到 API
  （`if (field !== 'tags') payload.field = field`），后端 `req.get('field', 'tags')`
  默认 'tags'，向后兼容零影响。

#### Step 8 · list 接口透传 + 文档列表客户标签列（✅）
- `api/db/services/document_service.py:78` `get_cls_model_fields` 加
  `cls.model.customer_tags`（**必修**：list 接口 SELECT 字段白名单缺少
  customer_tags 会让前端永远拿不到值，已修）。
- `web/src/pages/dataset/dataset/use-dataset-table-columns.tsx:267-302` 文档
  列表表格在 Tags 列后镜像加 `customer_tags` 列（最多 3 个 chip + Tooltip + `+N`）。

#### Step 9 · 文件列表过滤面板加客户标签（✅）
- `web/src/interfaces/database/document.ts:78-87` `IDocumentInfoFilter` 加
  `customer_tags` / `empty_customer_tags` / `non_empty_customer_tags` 可选字段。
- `web/src/pages/dataset/dataset/use-select-filters.ts` 新增
  `EMPTY_CUSTOMER_TAGS_FIELD` / `NON_EMPTY_CUSTOMER_TAGS_FIELD` 常量；
  filters 加 `customer_tags` group（含「无客户标签」/「有客户标签」+ canSearch）；
  filterGroup 把 `customer_tags` 加到 systemAttribute 列表。
- `web/src/hooks/use-document-request.ts` 镜像 tags 路径解析
  filterValue.customer_tags + empty/non_empty 标志位，透传给 `listDocument`。
- `api/apps/document_app.py:401-407, 491-493` `list_docs` 接收
  `customer_tags` / `has_empty_customer_tags` / `has_non_empty_customer_tags`，
  传给 service 层。
- `api/db/services/document_service.py:134, 242-261` `get_by_kb_id` 加
  `customer_tags_filter` / `has_empty_customer_tags` / `has_non_empty_customer_tags`
  参数 + 镜像 tags 的过滤逻辑（**注意**：客户标签**不做** `dir_/fileId_/auth_`
  系统前缀过滤，纯用户编辑）。

### 14.2 已确认的关键决策

1. **Step 1** 不动 `alter_db_add_column` 函数，保持全局 19+ 个迁移项一致行为。
2. **Step 2** customer_tag_kwd **强制写入空数组**（与现有 `tag_kwd`「有值才写」
   不一致）—— 新字段独有的迁移期防御，避免老 ES 索引 mapping 缺字段
   导致 `must_not exists` 命中全库。**仍然有 HIGH-1 风险**（见 14.4）。
3. **Step 4** 三个写入接口走"加 `field` 参数"而不是"新增独立接口"路径，
   用户已确认（"不复杂的接口直接合并"）。
4. **Step 9** 客户标签 filter group 暂不接 `documentFilter` 接口的聚合
   统计（不列已用过的客户标签清单），只放"无/有 + canSearch 输入框"。

### 14.3 测试入口（电脑回来后这么测）

```bash
# 1. 启动
docker compose -f docker/docker-compose-qh.yml restart ragflow-server
docker logs -f ragflow-server | grep -i "customer_tags\|migrate"

# 2. SQL 验证 MySQL 加列
SELECT customer_tags FROM document LIMIT 1;
# 期望：返回 NULL 或 '[]'，不报 Unknown column

# 3. 上传带 customer_tags 的文档
curl -X POST '/v1/document/upload' \
  -F 'kb_id=xxx' \
  -F 'tags=["产品文档"]' \
  -F 'customer_tags=["客户A","重要"]' \
  -F 'file=@xxx.md'

# 4. 等解析完成，调 verify 三方比对
GET /api/v1/milvus/verify?doc_id=<刚上传的 doc_id>
# 重点看 diff.customer_tags.{mysql,es,milvus,all_match,milvus_field_present}

# 5. 检索测试
POST /v1/chunk/retrieval_test
{"kb_id":"xxx","question":"test","customer_tags":["客户A"]}

POST /v1/chunk/retrieval_test
{"kb_id":"xxx","question":"test","customer_tags":[]}
# ⚠️ 这条最可能暴露 HIGH-1（mapping 缺字段导致全库扫描）

# 6. update 接口（前端按钮等价）
POST /v1/document/update_tags
{"doc_id":"...","tags":["VIP"],"field":"customer_tags"}

# 7. bulk_update / rm_by_tags / list 都按相同 field 切换路径走

# 8. 旧 caller 不传 field（向后兼容）
POST /v1/document/update_tags
{"doc_id":"...","tags":["业务"]}   # 期望按 tags 走，行为零变化

# 9. 前端
- 文件列表行内动作出现"编辑客户标签"按钮（双 tag 图标）
- 工具栏"批量编辑客户标签"按钮
- 表格 Tags 列右边出现"客户标签"列
- 漏斗过滤面板出现"客户标签" group（含 无/有 + 搜索框）
```

### 14.4 已知风险 / 测试时注意

| ID | 严重度 | 内容 | 触发条件 | 修复出口 |
|---|---|---|---|---|
| HIGH-1 | HIGH | ES dynamic template 不会给空数组 `[]` 创建 mapping，「强制写空数组让 mapping 落地」可能失效 | `customer_tags=[]` 检索且老索引未跑过任何非空 customer_tag_kwd 写入 | 待办 13.2 #5：ES mapping 自检兜底（拼 `must_not exists` 前 GET `_mapping` 确认字段存在） |
| HIGH-2 | HIGH | migrate_db ALTER 失败时 SELECT 会崩（Unknown column），无 fail-fast | 老库 + 多 worker 并发启动 + 非 1060 错误（如 metadata lock） | 重启后立刻 `SELECT customer_tags FROM document LIMIT 1` 验证 |
| HIGH-3 | HIGH | `update_tags` body `tags` 字段在 `field=customer_tags` 时承载客户标签列表（命名违和） | SDK / Java caller 同时填 `tags` + `customer_tags` 时被静默吞 customer_tags | OpenAPI / SDK 文档强约束；或后续引入 `tag_values` 别名 |
| MEDIUM-1 | MED | upload 接口 `tags` 字段没做元素类型校验（`customer_tags` 加了） | 恶意 caller 传 `tags=[1,2,3]` | 补 isinstance 校验（已有改进项，不本期引入） |
| MEDIUM-2 | MED | task_executor 主路径每次解析都查一次 MySQL Document（fallback 必触发） | 每个 doc | metadata service upload 时同步 customer_tags（架构改动，按需） |
| MEDIUM-3 | MED | `milvus_verify` `output_fields.insert(-1, ...)` 依赖 vector 在最后位置 | 未来改 schema 顺序 | 改成显式 append |
| MEDIUM-4 | MED | `dataset-action-cell.tsx` 用了内联类型导入 `import('...').IDocumentInfo` | TS 风格不统一 | 改成顶部 `import` 复用 |

### 14.5 还没做的（清单按优先级）

#### P0 健壮性（暂不做也能跑，看测试结果决定）
- [ ] 13.2 #5 ES mapping 自检兜底（看 HIGH-1 是否暴露）
- [ ] ES update 写 `[]` 走 painless `ctx._source.remove(...)` + `refresh='wait_for'`
- [ ] post-filter + over-fetch + MySQL 兜底回灌（Milvus 老 collection 暴露时）

#### P1 Java（maxkb4j）侧
见 `customer-tags-java-retrieval-spec.md` §3 / §11，全套未做。

#### P2 部署运维
- [ ] 13.3 #11 一次性回写脚本 `api/utils/scripts/backfill_customer_tag_kwd.py`
- [ ] 13.3 #12 docker/launch_backend_service.sh 加 backfill 触发
- [ ] 13.3 #13 Milvus 现有 collection 重建（让 customer_tag_kwd 字段落地）

#### P3 接口完整性（外部 / 小众路径）
- [ ] dify_retrieval.py 入参加 `customer_tag_kwd`
- [ ] api/apps/sdk/doc.py chunk return + add/update chunk 路径加 `customer_tag_kwd`
- [ ] api/apps/chunk_app.py L166-167 单 chunk 编辑 customer_tag_kwd

#### P4 前端补完
- [ ] zh.ts / en.ts i18n 翻译 key（fallback 中文都能显示，不影响功能）
- [ ] 上传弹窗 `FileUploadDialog` 加 customer_tags 输入框（**可能优先做**：
  对测试新文档自动带 customer_tags 流程很重要）

#### P5 Santa Round 2 nit（源码细节）
见 §13.1-13.4，全部未做。多数是在 Milvus 升级 2.5 / Java 实施时再处理。

### 14.6 git 状态

截至落地完成时（2026-05-09 21:27）：
- 25 files modified（13 后端 Python + 10 前端 TS + 1 配置 + 1 .gitignore）
- 4 untracked docs（含本文档及 java spec、其他无关 .md）
- 总修改量 +437 / -86 lines
- 已经过 `/everything-claude-code:code-review` 一轮：APPROVE WITH COMMENTS，
  无 CRITICAL，3 个 HIGH（HIGH-1/2/3 见上 14.4），4 个 MEDIUM。

### 14.7 续接提示（下次 session 优先做的事）

1. **测试拉起后第一时间** SQL 验证 customer_tags 列加成功。
2. **跑一次 customer_tags=[] 检索**确认 HIGH-1 是否暴露 → 决定要不要做
   ES mapping 自检（待办 13.2 #5）。
3. **/milvus/verify 看三方一致性**，重点 `diff.customer_tags.all_match`。
4. **上传弹窗加 customer_tags 输入**（P4 优先项），让端到端测试更顺手。
5. **Java 那边可以同步开**（参考 `customer-tags-java-retrieval-spec.md`）。

---

## 十五、第二轮实施进度（截至 2026-05-11）

> 上一轮（§14）落地了 customer_tags 主链路，但留下两个真 bug + 老 Milvus
> 数据未回填。本轮全部解决。**仍未提交 git**。

### 15.1 已完成的 Step（本轮）

#### Step 10 · `/api/v1/milvus/verify` 默认 tenant 修复（✅）
**Bug**：verify 默认用 `current_user.id` 当 tenant 查 ES/Milvus 索引。
团队/共享 KB 场景下 caller tenant ≠ KB owner tenant，导致查到空索引被
误读为"数据漂移"。
- `api/apps/restful_apis/milvus_sync_api.py::milvus_verify` 改解析顺序：
  显式 `tenant_id` 优先 → 否则用 `_verify_mysql` 拿到的 KB owner tenant
  → 再 fallback `current_user.id`。
- response 加 `tenant_id_source` 字段（`explicit / kb_owner / fallback_current_user`），
  一眼看出查的是哪个索引。

**Bug**（同接口）：doc_id 找不到时（如 URL 带空格）静默退回 caller tenant
查空索引，输出像漂移误导用户。
- `_do()` 检测 `mysql_info.found=false && 未显式传 tenant_id` →
  立即返回 NOT_FOUND（带 mysql.found=false 的 data 块）。
- 显式带 `?tenant_id=` 的脏数据排查场景仍可绕过。

#### Step 11 · `milvus_conn.py` 通用化扩字段机制（✅）
**目的**：原 `_ensure_ext_field_on_collection` 只硬写 ext_json 一个字段。
新加字段（如 customer_tag_kwd）不能复用，会逼着写第二个一模一样的方法。
- 缓存：`_ext_field_ensured/_unsupported`（单字段 set）→ `_field_ensured/
  _unsupported`（按字段名 dict[str, set]）。
- 新增 `_optional_field_specs()`：集中声明所有"老 collection 在线扩字段"
  的 spec，含 add_kwargs / index_params / log_label。**未来加新字段只在
  这里加一项**，下面所有方法自动覆盖。
- 新增 `_ensure_field_on_collection(collection, spec)`：通用版扩字段。
- 新增 `_ensure_all_optional_fields_on_collection(collection)`：单 collection
  把全部 spec 一次性补齐。
- 新增 `ensure_optional_fields(tenant_id)`：租户全 collection 一次性补齐，
  返回 `{collection: {field: status}}`。
- `ensure_collection` 自动调 `_ensure_all_optional_fields_on_collection`。
- `_ensure_ext_field_on_collection` / `ensure_ext_field` 保留为薄壳，
  转发到通用版（向后兼容）。
- `rag/utils/milvus_sync.py::sync_chunks_to_milvus` 入口的
  `ensure_ext_field` 调用换成 `ensure_optional_fields`，按字段分别打日志
  （`[OPT-FIELD ext_json]` / `[OPT-FIELD customer_tag_kwd]`）。

⚠️ **遗留风险（仅 Milvus 2.5+ 触发）**：
1. `_ensure_field_on_collection` 里 `release` → `create_index` → `load`
   未用 try/finally；`create_index` 抛异常时跳过 `load` → collection
   留 released 状态 → 该 tenant 检索全部返空。**升 Milvus 2.5+ 之前必须修。**
2. 并发场景：A 线程刚 add 完，B 线程同字段 add 触发"already exists"，
   被错标 unsupported。**升 Milvus 2.5+ 之前必须修**：在 line 285
   `if "UNIMPLEMENTED" in msg` 旁加 `if "already exist" in msg.lower()`
   分支识别为成功。

#### Step 12 · `/api/v1/admin/refresh_doc_fields` 端点（✅）
**目的**：Milvus 2.4 不支持在线扩字段，老 collection 缺
`customer_tag_kwd` → 必须 drop & 重建 collection 才能补上。需要一个
**字段不可知（field-agnostic）**的端点统一处理三层 reconcile，下次加新
字段不用重写脚本。
- `api/apps/restful_apis/milvus_sync_api.py` 新增端点：
  - 注册表 `DOC_LEVEL_SYNC_FIELDS`：3 个字段（tags/customer_tags/ext_json）
    的 mysql_col / es_field / type / normalize_mysql 配置。
    **未来加字段只在这里加一项**。
  - `_aggregate_es_value` / `_normalize_for_compare` / `_list_target_docs` /
    `_read_es_chunks_per_doc` helpers。
  - `_refresh_doc_fields_impl(tenant, kb_ids, doc_ids, fields, rebuild_milvus, dry_run)`
    三阶段 worker：
    - Phase 1: MySQL→ES 漂移检测 + update_by_query（仅写漂移字段）
    - Phase 2: drop tenant Milvus collection（rebuild_milvus=true 时）
    - Phase 3: 调 `sync_chunks_to_milvus` 全量灌回
    - **关键修复**：Phase 1→3 中间显式 `es.indices.refresh()`，否则
      sync_chunks_to_milvus scroll 读到半新半旧状态 → Milvus 写脏。
  - `_resolve_tenant_scope(tenant_id, kb_ids, all_tenants)`：支持
    `tenant_id` / `kb_ids`（自动反查 tenant，跨租户）/ `all_tenants=true`
    三选一，都不传报错防空 curl 误打。
  - 路由 handler `refresh_doc_fields()`：
    - `dry_run` **默认 false**（直接执行）
    - `rebuild_milvus=true` 必须搭配 `confirm_token == sorted(tenant_ids).join(",")`
      才能跑 destructive 操作；不带 token 时 error 消息直接告诉你 expected token
    - response 含 `scope.resolved_tenant_ids` / `summary.*` 跨租户聚合
- 内部 BATCH=20（chunk/doc < 500 安全），Phase 1 的对比是文档级聚合
  （ES 多 chunk union → 与 MySQL list 比 sorted set），**所有 chunk 间不
  一致的边界**（chunk distinct > 1）当前会被"取第一个非空值"漏掉，
  下一次编辑会重新对齐，可接受。

#### Step 13 · 生产数据全量回填（✅）
本轮**已对 0.177 现网执行**：
- Tenant 2 (`b388be82...`)：1 collection drop + 1 chunk 回灌，6.3 秒。
- Tenant 1 (`418fca42...`)：1 collection drop + 61025 chunk 回灌
  （+1064 KG chunk skipped），298.63 秒。
- 两个新 collection schema 都带 `customer_tag_kwd`（ARRAY<VARCHAR(128)>,
  max_capacity=50）+ `ext_json` + INVERTED 索引（kb_id/doc_id/tag_kwd/
  customer_tag_kwd/ext_json 5 个标量索引 + vector HNSW）。
- 端到端验证：Tenant 1 编辑一个 doc 的 customer_tags →
  bulk_update_tags → ES update_by_query → submit_milvus_tag_sync →
  sync_chunks_to_milvus → Milvus 360 chunks 全部 customer_tag_kwd 落地。
  verify 接口 `status=OK / *_match=true` 全绿。

#### Step 14 · 前端上传弹窗加 customer_tags 输入（✅，对应 §14.5 P4）
- `web/src/components/file-upload-dialog/index.tsx`：schema 加
  `customer_tags`，defaultValues 加 `[]`，在 tags 与 ext_json 之间插
  TagSelector form item。
- `web/src/hooks/use-document-request.ts::useUploadNextDocument`：
  mutation type 加 `customer_tags?: string[]`，FormData 追加
  JSON-encoded customer_tags（与 tags 同款，空数组不发送）。
- `web/src/pages/dataset/dataset/use-upload-document.ts`：从 form values
  解构 `customer_tags` 透传给 uploadDocument。
- `web/src/interfaces/request/knowledge.ts`：顺手补
  `IFetchDocumentListRequestBody` 缺失的 `customer_tags / has_empty_customer_tags
  / has_non_empty_customer_tags` 字段（上一轮 session 漏改的 type）。

#### Step 15 · 客户标签下拉数据源分离（✅）
**Bug**：编辑/批量编辑客户标签 + 上传弹窗"客户标签"输入 的下拉
**全部用了业务 tag_kwd 的聚合数据**（截图证实），与"客户标签"语义不符。
- `rag/nlp/search.py::all_tags`：加 `field` 参数（默认 `tag_kwd`），
  加白名单 `_TAG_AGGREGATABLE_FIELDS = {tag_kwd, customer_tag_kwd}`，
  非法值降级。
- `api/apps/kb_app.py::list_tags` / `list_tags_from_kbs`：接受
  `?field=customer_tag_kwd` query 参数透传。
- `web/src/services/knowledge-service.ts::listTag(knowledgeId, field?)`：
  field 拼到 query string。
- `web/src/hooks/use-knowledge-request.ts::useFetchTagList(knowledgeId?, field?)`：
  field 参数；`queryKey: ['fetchTagList', kbId, field]` 防 cache 串。
- `EditTagsModal` / `BulkEditTagsModal` 加 `tagField` prop 透传给 hook。
- `dataset-table.tsx` 客户标签那个 `<EditTagsModal>` 传
  `tagField="customer_tag_kwd"`；`index.tsx` 客户标签那个
  `<BulkEditTagsModal>` 同样。
- `file-upload-dialog/index.tsx` 客户标签 TagSelector 用独立
  `useFetchTagList(undefined, 'customer_tag_kwd')`。
- 全链路向后兼容：不传 field 默认 tag_kwd，老 caller 行为零变化。

### 15.2 §14 待办状态更新

| §14 待办 | 状态 |
|---|---|
| §14.5 P0 ES mapping 自检兜底 | ⚪ 未做（暂未暴露 HIGH-1） |
| §14.5 P0 painless `ctx._source.remove` + `refresh='wait_for'` | ⚪ 未做（refresh 已在 refresh_doc_fields 端点显式做了，临时缓解） |
| §14.5 P0 post-filter + over-fetch + MySQL 兜底 | 🔵 Java 侧仍待做（spec 已明确） |
| §14.5 P2 #11 一次性回写脚本 | ✅ 被 `/api/v1/admin/refresh_doc_fields` 通用端点替代 |
| §14.5 P2 #12 launch_backend_service.sh 加 backfill 触发 | 🟢 不必做了（端点支持 dry_run + 按需触发） |
| §14.5 P2 #13 Milvus 老 collection 重建 | ✅ 已对生产执行 |
| §14.5 P4 上传弹窗加 customer_tags 输入 | ✅ Step 14 |
| 新发现：客户标签下拉数据源串台 | ✅ Step 15 |

### 15.3 现网 Milvus 状态（0.177）

```
ragflow_b388be82..._d1024  : 1 chunk      schema ✅ 含 customer_tag_kwd + ext_json
ragflow_418fca42..._d1024  : 61385 chunk  schema ✅ 含 customer_tag_kwd + ext_json
所有 INVERTED 索引齐全（kb_id / doc_id / tag_kwd / customer_tag_kwd / ext_json）
向量 HNSW 索引齐全
```

### 15.4 仍待做（按优先级）

#### P0 升级 Milvus 之前必修
- [ ] `_ensure_field_on_collection` 加 try/finally 保证 release 后总能 reload（§15.1 Step 11 风险 1）
- [ ] `_ensure_field_on_collection` 加 "field already exists" 异常分支（§15.1 Step 11 风险 2）

#### P1 Java 侧（maxkb4j）
- [ ] 按 `customer-tags-java-retrieval-spec.md` §3 全套 P1 改动
- [ ] 老 Milvus collection 缺字段时 `collectionHasField` 跳过 + post-filter 兜底

#### P2 接口完整性
- [ ] dify_retrieval.py 入参加 `customer_tag_kwd`
- [ ] api/apps/sdk/doc.py chunk return + add/update chunk 路径加 `customer_tag_kwd`
- [ ] api/apps/chunk_app.py L166-167 单 chunk 编辑 customer_tag_kwd

#### P3 前端补完
- [ ] zh.ts / en.ts i18n 翻译 key（fallback 中文都能显示，不影响功能）

### 15.5 git 状态（本轮结束时）

本轮新增改动（在 §14.6 的 25 文件基础上叠加）：
- `api/apps/restful_apis/milvus_sync_api.py` ：+~400 行（refresh_doc_fields 端点 + verify 修复）
- `common/doc_store/milvus_conn.py` ：~150 行重构（通用化扩字段）
- `rag/utils/milvus_sync.py` ：~10 行（ensure_optional_fields 调用）
- `rag/nlp/search.py` ：+10 行（all_tags 加 field）
- `api/apps/kb_app.py` ：+10 行（list_tags 加 field 透传）
- `web/src/components/file-upload-dialog/index.tsx` ：+~30 行（customer_tags 输入）
- `web/src/hooks/use-document-request.ts` ：+~10 行（customer_tags FormData）
- `web/src/hooks/use-knowledge-request.ts` ：+~10 行（useFetchTagList field 参数）
- `web/src/services/knowledge-service.ts` ：+5 行（listTag field）
- `web/src/pages/dataset/dataset/use-upload-document.ts` ：+5 行（透传 customer_tags）
- `web/src/pages/dataset/dataset/edit-tags-modal/index.tsx` ：+~10 行（tagField prop）
- `web/src/pages/dataset/dataset/bulk-edit-tags-modal/index.tsx` ：+~10 行（tagField prop）
- `web/src/pages/dataset/dataset/dataset-table.tsx` ：+1 行（tagField="customer_tag_kwd"）
- `web/src/pages/dataset/dataset/index.tsx` ：+1 行（同上 bulk）
- `web/src/interfaces/request/knowledge.ts` ：+5 行（IFetchDocumentListRequestBody 补字段）

**生产侧**：tenant 2 + tenant 1 的 Milvus collection 已 drop & 重建，
数据已全量回灌。无 rollback 预案，但 ES 是事实源，理论上随时可再
`/api/v1/admin/refresh_doc_fields` 重跑。

### 15.6 下次 session 续接提示

1. **本轮所有改动尚未 commit**，先决定是分一个还是多个 commit。建议至少
   分三个：(a) verify bug 修复 + ensure_optional_fields 重构（`milvus_sync_api.py`
   tenant 修复 + `milvus_conn.py` 重构 + `milvus_sync.py` 调用方）；
   (b) refresh_doc_fields 新端点；(c) 前端上传 modal + 客户标签下拉分离。
2. **P0 两个 Milvus 2.5+ 风险**写好 TODO 注释（`milvus_conn.py::_ensure_field_on_collection`
   line ~308），现在不修也行（Milvus 2.4 触发不到），但升前必须做。
3. **Java 侧**按 spec 推进，本轮 ragflow 端已完整就位。
4. **/api/v1/admin/refresh_doc_fields** 用法见接口 docstring，未来加新
   doc-level 字段直接扩 `DOC_LEVEL_SYNC_FIELDS` 注册表即可。
5. 如果用户想做"运维面板"，可以基于 `dry_run=true` 输出做个简单 UI
   显示 phase1.drift_docs / phase3.estimated_chunks 给运维评估窗口。


