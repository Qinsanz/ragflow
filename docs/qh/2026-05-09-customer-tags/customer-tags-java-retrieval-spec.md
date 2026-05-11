# 客户标签（customer_tags）— Java 检索侧契约

> 作者：zhouqs · 编辑：claude (RAGFlow main_qh)
> 日期：2026-05-09
> 适用对象：`maxkb4j` 仓库（`D:\ai-qh\maxkb4j`）的开发者 / claude  
> 关联：`./customer-tags-feature-plan.md`（Python 写入侧实施方案，同目录）  
> 参考：`maxkb4j/docs/2026-04-19-retrieval/`（现有检索链路文档）

---

## 0. TL;DR

Python 侧（RAGFlow）正在新增一个 `customer_tags`（客户标签）字段，
作用与现有 `tags` 平行：用户人工编辑、文档级、向 chunk 平铺。

**双写边界**：
- **Python 写**：MySQL `document.customer_tags` → ES `customer_tag_kwd` →
  Infinity `customer_tag_kwd`。
- **Milvus 现网版本：v2.4.12**，**不支持** `add_collection_field` 也
  **不支持** `array_length()` expr（≥2.5 才有）。所以 customer_tags 在
  Milvus 路径上**只下推非空多值过滤**（`array_contains_any`），空数组语义
  完全靠 fusion 后置 post-filter 兜底（详见 §5）。
- **Java 读 + 检索过滤**：直连 ES / Milvus（按 `09_ORCHESTRATION.md` 的现有
  fusion + rerank 流程）。
- **Java 不写这些字段**（写入由 Python 侧统一负责），**且 Java 不主动建 collection**
  （只读，避免抢先建出与 Python schema 不一致的 collection）。

**核心要求**：
1. 检索接口入参支持 `customer_tags`，语义与 `tags` 完全镜像（IN / OR，
   空数组 = NOT EXISTS）。
2. **字段缺失绝不能 500**：现网 Milvus 2.4 老 collection 必然没有
   `customer_tag_kwd`；ES 老索引在 Python 侧首次回写脚本（见 Python 文档 §六）
   跑过之前也可能没有该字段。Java 必须**双重兜底**：
   - 先在 Milvus expr 层 `collectionHasField` 检查跳过；
   - 再在 fusion + 元数据补全之后、**rerank 之前**做应用层 post-filter；
   - **post-filter 必须配 over-fetch**（`size *= 2`），防止剔除后页面 < topK。
3. **不需要在 Java 侧写迁移脚本**：所有 schema 演进由 Python 侧 ensure 链路负责。

---

## 1. 字段命名（双方必须严格对齐）

| 层 | Java 那边读到的字段名 | 类型 | 来源 |
|---|---|---|---|
| ES `chunk` index `_source` | `customer_tag_kwd` | `keyword` 数组 | Python `dataStore.update / insert` 时落，dynamic template 自动建 |
| Infinity 表列 | `customer_tag_kwd` | `varchar`（whitespace-# 分析器） | Python 启动时 `_create_table_or_align_columns` 自动 add_columns |
| Milvus 集合字段 | `customer_tag_kwd` | `Array<VarChar>`，maxCapacity=50 | Python `_ensure_field_on_collection` 在线扩字段（≥2.5）；2.4 fallback 跳过 |
| MySQL `document` | `customer_tags` | `LONGTEXT`，存 JSON 数组 | Python `migrate_db()` 启动加列，幂等 |
| Java DTO 字段名 | `customerTags` / `customerTagKwd` | `List<String>` | camelCase；JSON 字段名通过 `@SerializedName("customer_tags")` / `@SerializedName("customer_tag_kwd")` 映射 |

**约定**：
- HTTP 入参（snake_case）：`customer_tags`
- ES / Milvus / Infinity 字段（snake_case）：`customer_tag_kwd`
- Java 类字段（camelCase）：`customerTags` / `customerTagKwd`

> Java 侧不允许出现 `customerTag`、`customer_tag`、`custTags` 之类的偏差命名。
> 任何新字段沿用相同口径。

---

## 2. 检索语义（必须严格镜像 `tag_kwd`）

| 场景 | 入参 | ES DSL（filter 子句） | Milvus expr | Infinity SQL |
|---|---|---|---|---|
| 单值 | `customer_tags=["A"]` | `terms.customer_tag_kwd=["A"]` | `array_contains_any(customer_tag_kwd, ["A"])` | `(filter_fulltext('customer_tag_kwd_whitespace_#','A') OR customer_tag_kwd LIKE '%A%')` |
| 多值（OR） | `customer_tags=["A","B"]` | `terms.customer_tag_kwd=["A","B"]` | `array_contains_any(customer_tag_kwd, ["A","B"])` | 多个 `OR` |
| 空数组（NOT EXISTS） | `customer_tags=[]` | `must_not exists.customer_tag_kwd` | `customer_tag_kwd is null OR array_length(customer_tag_kwd) == 0` | `customer_tag_kwd IS NULL OR = '' OR = '[]'` |
| 不传 / null | — | 不参与 filter | 不参与 expr | 不参与 SQL |
| 与 `tags` 同时传 | `tags=["X"], customer_tags=["A"]` | 两个独立 filter，**AND** | `... and array_contains_any(customer_tag_kwd, ["A"])` | 两个 SQL 子句 AND |

**绝不允许的偏差**：
- 把多值当作 AND（multi-tag-must）—— 我们就是 OR / IN。
- 把 `customer_tags=[]` 视为「不参与过滤」—— Python 侧把它解释成
  「明确要找未打客户标签的 chunk」，Java 必须保持镜像，不能产生不一致。
- 参与 rerank 的 `tag_feas` rank-features —— **本期 customer_tags 不接 rank**，
  纯硬过滤。`tag_feas` 留给现有 auto-tagging 链路独占。

---

## 3. Java 改动清单（按优先级）

> 行号基于 `D:\ai-qh\maxkb4j` 当前主干 (`maxkb4j-service/maxkb4j-knowledge`)。
> 实际修改时如行号偏移，按方法名定位即可。

### P1 · 检索链路核心（必改）

#### 3.1 `SearchRequest.java`
- **位置**：`tagKwd` 字段（约 L39）之后。
- **改动**：
  ```java
  /** 客户标签过滤；语义与 tagKwd 完全镜像（IN/OR），null = 不过滤，空 List = NOT EXISTS */
  private List<String> customerTagKwd;
  ```
- 同时给 builder / getter / setter 同步加。

#### 3.2 `RetrievalRequest.java`（HTTP 入参 DTO）
- **位置**：`tags` 字段（约 L26-27）之后。
- **改动**：
  ```java
  @SerializedName("customer_tags")
  private List<String> customerTags;   // 必须保持 null 默认值，不能 = new ArrayList<>()
  ```
- ⚠️ **强制要求**（Round 1 reviewer A nit#1）：**不能**写成
  `private List<String> customerTags = new ArrayList<>();`，否则 Gson 反序列化
  老 caller（不传 `customer_tags` 字段）时会被赋值为空数组 `[]`，
  按本 spec 的语义会被解读为「过滤未打标」，破坏向后兼容。
  保持 null = 不传 = 不参与过滤。

#### 3.3 `DirectRetrievalAdapter.toSearchRequest()`
- **位置**：`tagKwd(req.getTags())` 那行之后（约 L47）。
- **改动**：
  ```java
  .customerTagKwd(req.getCustomerTags())
  ```

#### 3.4 `DirectSearchService.retrieval()` / `retrievalWithPrepared()`
- **位置**：并行调用 `esSearchService.bm25Search` / `milvusSearchService.vectorSearch`
  的实参列表（约 L346 / L369、L598 / L620）。
- **改动**：把 `request.getCustomerTagKwd()` 一并传入两个下游方法。

#### 3.5 `EsSearchService`

##### `bm25Search()` (约 L58-206)
- **方法签名**：参数表新增 `List<String> customerTagKwd`（约 L64）。
- **filter 段**（约 L133-141）：紧跟 `tag_kwd` 的 terms filter 之后追加：
  ```java
  if (customerTagKwd != null) {
      if (customerTagKwd.isEmpty()) {
          // 空 List = 找未打客户标签的文档
          boolQuery.mustNot(Query.of(q -> q.exists(e -> e.field("customer_tag_kwd"))));
      } else {
          boolQuery.filter(Query.of(q -> q
              .terms(t -> t
                  .field("customer_tag_kwd")
                  .terms(tv -> tv.value(customerTagKwd.stream()
                      .map(FieldValue::of).collect(Collectors.toList())))
              )
          ));
      }
  }
  ```
- **_source includes**（约 L158-174）：把 `"customer_tag_kwd"` 加入返回字段，
  让上层能透传。

##### `matchAllByTagKwd()` (约 L374-437)
- 同样把 `customerTagKwd` 加进参数 + filter（同上模板）。
- **关键**：**不要**新增 `matchAllByCustomerTagKwd()` 平行方法。
  当前 `matchAllByTagKwd` 已经是「主查询零命中时放宽其它条件、保留 tag filter」
  的兜底，新增 customer_tag_kwd 应当**进入同一 filter 列表**，与 tag_kwd 共同生效。

##### `matchAllByDocIds()` (约 L457-531)
- 同上，加 customerTagKwd 参数 + filter（约 L497-505）。

##### `getByIds()`（如果存在）
- `_source` includes 加 `customer_tag_kwd`，让 fusion 后补全文档时能拿到。

#### 3.6 `MilvusSearchService`

##### Schema / 集合定义（约 L487-489）
- 新增字段常量：
  ```java
  public static final String FIELD_CUSTOMER_TAG_KWD = "customer_tag_kwd";
  ```
- 在 ensureCollection / createCollectionParam 处仿照 `tag_kwd` **同步声明**
  （即使 Java 通常只读，也必须把 schema 与 Python 对齐）：
  ```java
  FieldType customerTagKwdField = FieldType.newBuilder()
      .withName(FIELD_CUSTOMER_TAG_KWD)
      .withDataType(DataType.Array)
      .withElementType(DataType.VarChar)
      .withMaxLength(128)
      .withMaxCapacity(50)
      .build();
  ```
- ⚠️ **重要**（Round 1 reviewer A nit#3 指出）：
  - **Java 不主动 add_collection_field**：让 Python 侧 `_ensure_field_on_collection`
    负责（Milvus 2.4 上会抛 UNIMPLEMENTED 进 fallback，这是预期行为）。
  - **Java 不应该先于 Python 启动并触发 ensureCollection 建集合**。
    建议 Java 启动顺序里在调 ensureCollection 前等 Python 的 init 健康检查
    （或者 Python 的 server_conf 提供"已就绪"flag），避免 Java 抢先建出
    **不含 customer_tag_kwd** 的 collection 后 Python add_collection_field
    在 2.4 又失败 → 永久缺字段。
  - **describeCollection 时检查字段是否存在**，缺字段就跳过 customer_tag_kwd
    过滤（记 INFO 日志，不抛异常）。详见第 5 节。

##### `buildFilter()` (约 L545-570)
- 紧跟现有 `tag_kwd` 处理之后追加：
  ```java
  if (customerTagKwd != null) {
      if (customerTagKwd.isEmpty()) {
          // Milvus 没有原生 NOT EXISTS for Array，用 array_length == 0
          if (filter.length() > 0) filter.append(" and ");
          filter.append("array_length(").append(FIELD_CUSTOMER_TAG_KWD).append(") == 0");
      } else if (collectionHasField(collection, FIELD_CUSTOMER_TAG_KWD)) {
          if (filter.length() > 0) filter.append(" and ");
          filter.append(customerTagKwd.stream()
              .map(MilvusSearchService::quoteLiteral)
              .collect(Collectors.joining(", ",
                  "array_contains_any(" + FIELD_CUSTOMER_TAG_KWD + ", [", "])")));
      } else {
          log.info("collection {} lacks {}; skip filter (compat)",
              collection.getName(), FIELD_CUSTOMER_TAG_KWD);
      }
  }
  ```
- `collectionHasField()` 是 Java 侧的 schema 缓存查询，避免每次 RPC。

##### `vectorSearch()` (约 L153)
- 参数表新增 `List<String> customerTagKwd`，传给 `buildFilter`。

##### `insert()` （如果 Java 也走写入路径）
- 本期 Java **不写入** `customer_tag_kwd`，由 Python 侧统一负责。
- 但若 Java 未来要写：参考 Python `milvus_sync.py` L240 的 `source.get(...)` + default
  `[]` 模式，并且**在写入前检查 schema 字段是否存在**，缺则 skip。

#### 3.7 `MilvusChunk.java`
- **位置**：`tagKwd` 字段（约 L37）之后。
- **改动**：
  ```java
  @SerializedName("customer_tag_kwd")
  private List<String> customerTagKwd;
  ```

### P2 · HTTP 接口契约（建议同期）

#### 3.8 检索响应 DTO
- 如果 Java 侧检索响应里目前会回显 `tags` 给前端，那就**同步把 customer_tags 也回显**。
- 若 Java 不需要展示，至少在内部 DTO 把字段透传保留，便于后续接 UI。

#### 3.9 Controller 层
- `RetrievalController` 接收 `customer_tags` body 字段，校验是 `List<String>`，
  非法值返回 400 而不是 500。

### P3 · 编排层兼容（必改 — Milvus 2.4 兜底）

`09_ORCHESTRATION.md` 描述的 fusion → rerank 流程，customer_tags 影响：
- **第②步**：并行查询时下推过滤（ES 必下推，Milvus 老 collection 缺字段则 skip）。
- **新增第⑥步前**：**fusion + rerank 之后、分页返回前**，做一次应用层
  post-filter（详见 5.2）。这是 Milvus 2.4 现状下保证语义正确的唯一办法。

---

## 4. 检索 DSL 示例（直接拷贝调试）

### 4.1 ES BM25（Java HighLevelClient 等价的 raw JSON）

```json
POST /ragflow_<tenant_id>/_search
{
  "size": 50,
  "query": {
    "bool": {
      "must": [
        { "match": { "content": { "query": "客户A 的产品手册" } } }
      ],
      "filter": [
        { "terms": { "kb_id": ["d628f0c2451f11f19a72d7959e6cab27"] } },
        { "terms": { "tag_kwd": ["产品文档"] } },
        { "terms": { "customer_tag_kwd": ["客户A", "重要"] } }
      ]
    }
  },
  "_source": ["doc_id", "content_with_weight", "tag_kwd", "customer_tag_kwd"]
}
```

**未打客户标签检索（NOT EXISTS）**：
```json
"filter": [
  ...
  { "bool": { "must_not": [ { "exists": { "field": "customer_tag_kwd" } } ] } }
]
```

### 4.2 Milvus

```text
search request:
  collection: ragflow_<tenant_id>_<dim>
  expr: kb_id == "d628f..." and array_contains_any(tag_kwd, ["产品文档"])
        and array_contains_any(customer_tag_kwd, ["客户A","重要"])
  output_fields: ["chunk_id","doc_id","tag_kwd","customer_tag_kwd","ext_json"]
  vector: <embed(query)>
  top_k: 50
```

**未打客户标签**：`array_length(customer_tag_kwd) == 0`

### 4.3 Infinity（参考；Java 一般不直连 Infinity，本节给 RAGFlow Python 用）

```sql
SELECT chunk_id, doc_id, content_with_weight, tag_kwd, customer_tag_kwd
FROM ragflow_<tenant_id>
WHERE kb_id = 'd628f...'
  AND (filter_fulltext('tag_kwd_whitespace_#', '产品文档') OR tag_kwd LIKE '%产品文档%')
  AND ((filter_fulltext('customer_tag_kwd_whitespace_#', '客户A') OR customer_tag_kwd LIKE '%客户A%')
        OR (filter_fulltext('customer_tag_kwd_whitespace_#', '重要') OR customer_tag_kwd LIKE '%重要%'))
ORDER BY ...
LIMIT 50;
```

---

## 5. 字段缺失容错 + Milvus 2.4 兜底（Java 侧硬要求 — Round 2 重写）

### 5.1 现网背景（不是 if，是 fact）

| 层 | 现状 | Java 应对 |
|---|---|---|
| ES | dynamic template；Python 侧首启会跑一次回写脚本（`backfill_customer_tag_kwd`，见 Python 文档 §六）让 mapping 落地 | 写检索 DSL 时直接用 `customer_tag_kwd`；**但若该索引仍未跑过回写**（mapping 缺字段），`must_not exists` 会命中全库 → Java 必须先做 mapping 检查再决定要不要下推 `must_not exists` |
| **Milvus 2.4.12**（容器 `ragflow-milvus`） | **不支持** `add_collection_field` 也**不支持** `array_length()` expr | 1) `array_contains_any` 只对**非空多值**下推；2) `customer_tags=[]` 完全不下推 Milvus；3) describeCollection 缓存（带 60s TTL） → 没字段就跳过 |
| MySQL | Python 侧 `migrate_db()` 会自动加列；老行回填 NULL→'[]' | Java 不读 `document.customer_tags`（除非展示需要），用 `JSON.parseArray()` 兜底 |
| Infinity | Python 侧 `add_columns` 自动对齐 | Java 不直连，零负担 |

### 5.2 检索流程改造（最关键）

`09_ORCHESTRATION.md` 现有 `DirectSearchService.retrieval()` 的步骤是：

```
① 分词 + Embedding
② 并行 ES BM25 + Milvus 向量召回（各自 size = rerankLimit）
③ RRF fusion → fusedChunkIds
④ esSearchService.getByIds(fusedChunkIds) 补全文档元数据
⑤ HybridReranker.rerank(chunks)
⑥ 阈值过滤 + subList(start, start+pageSize) 分页
```

**Round 2 修订后的 customer_tags 流程**：

```
① 同上
② 并行召回，但当 customerTags != null 时 size *= K_OVERFETCH（默认 2）
   - ES 路：terms.customer_tag_kwd（带 mapping 检查）+ over-fetched size
   - Milvus 路：仅在 collectionHasField=true 且 needed 非空时下推
                array_contains_any，否则不下推（等 ④/④.5 兜底）
③ RRF fusion
④ esSearchService.getByIds(fusedChunkIds) 补全元数据
   ④.5 (新增) 二次兜底：getByIds 返回的 chunk 中仍缺 customer_tag_kwd 的，
        从 MySQL document.customer_tags 回灌（按 doc_id 分组批量查）
⑤ (新增) post-filter — 在 rerank 之前 — 按 customerTags 硬过滤
⑥ HybridReranker.rerank(filteredChunks)
⑦ 阈值过滤
⑧ subList(start, start+pageSize) 取本页 pageSize 条；不足时返回 has_more=false
```

**关键修订点**：

| 修订点 | 解决的 BLOCKER | 实现位置 |
|---|---|---|
| size *= 2 over-fetch | reviewer B BLOCKER #1 (post-filter 破坏 top-K) | `DirectSearchService.retrieval()` 调用 ES/Milvus 前 |
| getByIds 之后再做兜底回灌 | reviewer A BLOCKER #7、reviewer B BLOCKER #3 (Milvus 单边召回 chunk 缺 customer_tag_kwd 元数据被误剔) | 紧跟 `④ esSearchService.getByIds` 之后 |
| post-filter 放在 rerank **前** | reviewer B BLOCKER #1 (rerank 候选集 / 分页) | 调换 ⑤⑥ 顺序 |
| 严格区分「字段缺失」与「字段为空」 | reviewer A BLOCKER #7 | 用 `chunk.getRawSourceMap().containsKey(...)` 而不是 `getCustomerTagKwd() == null` |

### 5.3 Java 代码骨架（直接抄）

#### `MilvusSearchService.collectionHasField()`（带 60s TTL）

```java
// 与现有 collectionExistsCache (TTL 60s) 同形态，避免 hot-path RPC + 失效问题
private static final long SCHEMA_CACHE_TTL_MS = 60_000L;
private final Map<String, CachedSchema> schemaCache = new ConcurrentHashMap<>();

private record CachedSchema(Set<String> fields, long expireAt) {}

private boolean collectionHasField(String collectionName, String field) {
    long now = System.currentTimeMillis();
    CachedSchema cached = schemaCache.get(collectionName);
    if (cached == null || cached.expireAt() < now) {
        // miss / expired：重新拉
        Collection col = new Collection(collectionName, alias);
        Set<String> names = col.getSchema().getFieldsList().stream()
            .map(FieldSchema::getName).collect(Collectors.toUnmodifiableSet());
        cached = new CachedSchema(names, now + SCHEMA_CACHE_TTL_MS);
        schemaCache.put(collectionName, cached);
    }
    return cached.fields().contains(field);
}
```

#### `MilvusSearchService.buildFilter()` — 新增 customer_tag_kwd 分支

```java
// 仅在「needed 非空」+「collection has field」时下推
if (customerTagKwd != null && !customerTagKwd.isEmpty()
        && collectionHasField(collection.getName(), FIELD_CUSTOMER_TAG_KWD)) {
    if (filter.length() > 0) filter.append(" and ");
    filter.append(customerTagKwd.stream()
        .map(MilvusSearchService::quoteLiteral)
        .collect(Collectors.joining(", ",
            "array_contains_any(" + FIELD_CUSTOMER_TAG_KWD + ", [", "])")));
}
// customerTagKwd == null → 不过滤
// customerTagKwd.isEmpty() → Milvus 2.4 没法表达 array_length==0，完全不下推，靠 post-filter
// collection 缺字段 → 不下推，靠 post-filter
```

#### `EsSearchService.bm25Search()` — 加 mapping 检查

```java
// 新增工具方法（与 schemaCache 同形态，60s TTL）
private boolean indexHasField(String index, String field) { ... }

// filter 段
if (customerTagKwd != null) {
    if (customerTagKwd.isEmpty()) {
        if (indexHasField(index, "customer_tag_kwd")) {
            boolQuery.mustNot(Query.of(q -> q.exists(e -> e.field("customer_tag_kwd"))));
        } else {
            // mapping 没字段，must_not exists 会命中全库 → 跳过该 filter
            // 后续靠 post-filter 兜底
            log.warn("index {} mapping has no customer_tag_kwd; skip must_not exists, "
                   + "post-filter will handle. Consider running backfill_customer_tag_kwd.", index);
        }
    } else {
        boolQuery.filter(Query.of(q -> q
            .terms(t -> t.field("customer_tag_kwd")
                         .terms(tv -> tv.value(customerTagKwd.stream()
                             .map(FieldValue::of).collect(Collectors.toList()))))));
    }
}
```

#### `DirectSearchService.retrieval()` — over-fetch + 兜底回灌 + post-filter

```java
boolean hasCustomerTagFilter = req.getCustomerTags() != null;
int rerankLimit = computeRerankLimit(pageSize);
if (hasCustomerTagFilter) {
    rerankLimit = Math.min(rerankLimit * K_OVERFETCH, RERANK_CANDIDATE_HARD_CAP);
}
// 调用 ES/Milvus 时传入扩大后的 size

// ... 走完 ② ③ ④ getByIds ...

// ④.5 兜底：仍缺 customer_tag_kwd 的 chunk 从 MySQL document.customer_tags 回灌
if (hasCustomerTagFilter) {
    List<Chunk> needBackfill = chunks.stream()
        .filter(c -> !c.getRawSource().containsKey("customer_tag_kwd"))
        .collect(Collectors.toList());
    if (!needBackfill.isEmpty()) {
        Set<String> docIds = needBackfill.stream()
            .map(Chunk::getDocId).collect(Collectors.toSet());
        Map<String, List<String>> doc2tags = documentMapper
            .selectCustomerTagsByIds(docIds);   // SELECT id, customer_tags FROM document WHERE id IN (?)
        for (Chunk c : needBackfill) {
            List<String> tags = doc2tags.getOrDefault(c.getDocId(), Collections.emptyList());
            c.setCustomerTagKwd(tags);
            c.getRawSource().put("customer_tag_kwd", tags);  // 标记字段已知
        }
    }

    // ⑤ post-filter — 严格区分「字段已知为空」vs「字段已知非空」
    List<String> needed = req.getCustomerTags();
    if (needed.isEmpty()) {
        chunks = chunks.stream()
            .filter(c -> c.getCustomerTagKwd() == null || c.getCustomerTagKwd().isEmpty())
            .collect(Collectors.toList());
    } else {
        Set<String> needSet = new HashSet<>(needed);
        chunks = chunks.stream()
            .filter(c -> {
                List<String> got = c.getCustomerTagKwd();
                return got != null && got.stream().anyMatch(needSet::contains);
            })
            .collect(Collectors.toList());
    }
}

// ⑥ rerank（在过滤后的较小集合上跑，性能更好）
chunks = hybridReranker.rerank(chunks);

// ⑦ 阈值
// ⑧ subList(start, start + pageSize)
```

### 5.4 元数据合并优先级（reviewer B Q）

同一 chunk_id 被 ES 和 Milvus 都召回时，元数据**以 ES `_source` 为准**
（`getByIds` 是从 ES 拉的）。Milvus 召回侧不携带元数据，只贡献相似度分。
fusion 合并时 `chunkMap.put(id, esChunk); chunkMap.putIfAbsent(id, milvusChunk)`。

### 5.5 何时可以摘掉 post-filter

Milvus 升级到 ≥2.5 + Python 跑过 `_ensure_field_on_collection` 之后，
**仍然保留 post-filter 不动** —— cost 接近零，多一道防线，且 schemaCache
TTL 60s 自愈，运维零干预。除非有性能数据明确表明它是瓶颈，否则不优化。

---

## 6. 双写顺序与一致性 — 与现有 tags 完全一致

**重要：与现有 `update_tags`（`document_app.py` L1127-1220）口径完全一致**
（zhouqs 已确认）。Java 侧不需要为 customer_tags 引入任何新的补偿 / 重试 /
状态查询机制 —— 行为与 tags 同（同样窗口期、同样的「可能 ES 已改 Milvus 还旧」）。

```
用户调 /document/update_customer_tags
        │
        ▼  (Python 端)
    ① MySQL UPDATE document SET customer_tags = '["A","B"]'   ← try 外，失败 raise 500
        │
        ▼
    ② DocMetadataService 更新 metadata                          ← 失败只 log，不抛
        │
        ▼
    ③ ES dataStore.update(...customer_tag_kwd=["A","B"])         ← 失败只 log，不抛
        │ （写空数组时改用 painless script 删字段，
        │   修复 reviewer A BLOCKER #2）
        ▼
    ④ submit_milvus_tag_sync(...)（异步）                        ← best-effort
        │
        ▼  返回前端 200（哪怕 ②③④ 全失败）
```

**Java 侧应对**：
- 检索时机不强约束 —— 与 tags 同口径，业务侧零认知差。
- 不做客户端补偿、不做版本号检查、不做最终一致探针。
- post-filter（§5.3）已经天然兜底「ES 已改 Milvus 还旧」的窗口期：
  Milvus 单边召回的 chunk 走兜底回灌从 MySQL `document.customer_tags`
  拿最新值，post-filter 用最新值过滤，**结果正确**。

## 6.5 `rm_by_tags` 接口的 `field` 参数（reviewer B BLOCKER #6）

Python 侧 `/document/rm_by_tags` 加可选参数 `field`，**默认 `tags`**。
Java caller 必须显式传或者依赖默认值：

```java
// 删按业务标签（现有调用方零修改）
deleteByTags(kbId, List.of("产品文档"));   // field 默认 tags

// 删按客户标签（新增能力）
deleteByCustomerTags(kbId, List.of("客户A"));
// → POST /document/rm_by_tags  body={kb_id, tags:["客户A"], field:"customer_tags"}
```

**强约束**：
- Python 端 `req.get('field', 'tags')` —— **不能** `req.get('field')` 否则 None
  会触发后续 `if field not in (...)` 类校验 KeyError。
- Java client 调用 `rm_by_tags` 时若不传 `field`，Python 必须按 `tags` 处理，
  保持现有调用方 100% 向后兼容。
- 任何方向的 SDK 都需要单测覆盖「不传 field」场景。

---

## 7. 测试用例（Java 侧）

### 7.1 单元
- `RetrievalRequest` 反序列化 `customer_tags` 字段：包含、为空数组、为 null。
  **三种状态行为不同**（向后兼容必须保证）：
  - 不传字段 → null → 不参与过滤
  - `"customer_tags": null` → null → 同上
  - `"customer_tags": []` → 空数组 → 找未打客户标签
  - `"customer_tags": ["A"]` → 非空 → IN 过滤
- `RetrievalRequest.customerTags` **不**带默认值 `= new ArrayList<>()`，
  通过单测保证 Gson 反序列化无字段时为 null（而非空数组）。
- `EsSearchService.bm25Search` 四种 customer_tag_kwd 入参（多值 / 空 + mapping
  有字段 / 空 + mapping 无字段 / null）生成的 ES DSL 行为正确。
- `MilvusSearchService.buildFilter` 三种状态（needed=null / needed=[] /
  needed 非空 + collection 缺字段）下都不下推 expr，且不抛异常。
- `schemaCache` 在 60s 后自动失效，确认能感知 Milvus 升级 + Python 补字段后
  的 schema 变化。

### 7.2 集成
- 用 RAGFlow Python 在某 KB 下传一个文档，customer_tags=["客户A","重要"]，
  Java 检索 `customer_tags=["客户A"]` 能命中。
- customer_tags=[]（明确未打标）能挑出未打客户标签的 chunk。
- 与 `tags` 同时使用：`tags=["产品文档"], customer_tags=["重要"]` 命中 AND 集合。
- **fixture（Round 2 新增）**：100 doc，20 doc 走过 `update_customer_tags`、
  80 doc 没动过：
  - `customer_tags=["A"]` 命中 20 doc 中标 A 的 chunk
  - `customer_tags=[]` 命中 80 doc + 20 doc 中明确清空过的 chunk
  - 不传 customer_tags 命中所有 100 doc
- **Milvus 2.4 兜底测试**（现网就是这种状态）：在 v2.4.12 集群上，
  确认：
  - Milvus 召回阶段对 `customer_tag_kwd` 不过滤（缺字段 + array_length 不支持双重原因）
  - getByIds 回灌后兜底 SELECT MySQL 把缺失元数据补齐
  - post-filter 把不该出现的 chunk 剔除，剩余结果正确
  - over-fetch 后实际返回的 page size 不少于用户请求的 pageSize（除非真的不够这么多）
- **ES mapping 缺字段测试**：构造一个 ES 索引 mapping 中没 customer_tag_kwd
  的状态（升级后未跑回写脚本），验证 `customer_tags=[]` 不会触发全库扫描，
  WARN 日志生效。
- **rm_by_tags 兼容测试**：旧 caller 不传 `field` 时按 `tags` 处理；
  新 caller 传 `field=customer_tags` 时按 customer_tags 处理。

### 7.3 对账测试（双方一致性）
- 同一组 query + 过滤条件，分别走 Python `/v1/retrieval` 与 Java `/retrieval`，
  返回的 chunk_id 集合应该一致（顺序可不同）。
- 这条放到 `maxkb4j/docs/2026-04-25-retrieval-debug-harness/` 现有的 harness 里。

---

## 8. 验收标准

- [ ] Java 检索接口接受 `customer_tags` 入参，IN 语义命中预期。
- [ ] 老 ES 索引 / Milvus collection 上 customer_tag_kwd 缺失，**不报错**。
- [ ] 与 `tags` 组合过滤 AND 语义正确。
- [ ] 检索响应里 chunk 携带 `customer_tag_kwd`，便于前端展示。
- [ ] 与 Python 端 `/v1/retrieval` 在同一组 query 下返回一致 chunk 集合。
- [ ] 接入 `maxkb4j/docs/2026-04-25-retrieval-debug-harness` 跑通对账。

---

## 9. 不在本期范围

- Java 侧写入 `customer_tag_kwd`（写入由 Python 侧统一负责，避免双写竞态）。
- `dialog.tags` 加 `customer_tags`（对话级过滤），下个迭代单独评估。
- customer_tags 参与 rerank 加权（rank-features），不在本期。
- Java 端给 customer_tags 提供 CRUD 接口（用户编辑走 Python 侧 `/document/update_customer_tags`，
  Java 不直接写 MySQL `document.customer_tags`）。

---

## 10. 联系点

| 接口 / 字段 | 联系人 | 备注 |
|---|---|---|
| Python 写入端（`/document/update_customer_tags`）| RAGFlow main_qh | 本仓 `docs/qh/2026-05-09-customer-tags/customer-tags-feature-plan.md` |
| Java 检索端 | maxkb4j | 本文档 |
| 数据双写一致性 | 共同维护 | 测试用 `2026-04-25-retrieval-debug-harness` |

---

## 11. 实施待办清单（Santa Round 2 复审遗留）

> Round 1 的业务设计 BLOCKER 已全修；本节是 Round 2 复审暴露的 maxkb4j
> 源码级实施细节。**实施每完成一条勾掉一个**。

### 11.1 Chunk 数据结构（P0 — 修方案的虚构 API）

- [ ] **fusion 后 chunks 实际是 `List<Map<String,Object>>` 不是 POJO**
  - 现状：`maxkb4j-service/maxkb4j-knowledge/.../DirectSearchService.java`
    L337/L382 chunks 类型为 `List<Map<String,Object>>`；本文档 §5.3 写的
    `c.getRawSource()` / `c.setCustomerTagKwd()` / `c.getCustomerTagKwd()`
    全部不存在
  - 改动：把 §5.3 代码骨架全部改为 Map 形态：
    ```java
    // 兜底回灌
    List<Map<String,Object>> needBackfill = chunks.stream()
        .filter(c -> !c.containsKey("customer_tag_kwd"))
        .collect(Collectors.toList());
    ...
    for (Map<String,Object> c : needBackfill) {
        c.put("customer_tag_kwd", doc2tags.getOrDefault(docId, List.of()));
    }
    // post-filter
    chunks = chunks.stream()
        .filter(c -> {
            @SuppressWarnings("unchecked")
            List<String> got = (List<String>) c.get("customer_tag_kwd");
            return needed.isEmpty() ? (got == null || got.isEmpty())
                                    : (got != null && got.stream().anyMatch(needSet::contains));
        })
        .collect(Collectors.toList());
    ```
  - 验证：编译通过；`DirectSearchService` 单测 mock fusion chunks 后 post-filter

- [ ] **`MilvusChunk` 加 `customerTagKwd` 字段（如果走 POJO 路径）**
  - 现状：`MilvusChunk.java` 只有 chunkId/kbId/docId/tagKwd/vector
  - 改动：仅当 maxkb4j 在哪条路径上真的把 Map 转成 MilvusChunk 时才加
    （grep `new MilvusChunk` 确认）。如果只是召回时 Map → 后续不再转 POJO，
    可以**不加**，post-filter 直接对 Map 操作即可
  - 验证：grep 结果决定

### 11.2 MyBatis Mapper（P0 — 兜底回灌依赖）

- [ ] **`DocumentMapper.selectCustomerTagsByIds` + `DocumentEntity.customerTags` + Mapper.xml**
  - 现状：`DocumentMapper.java` 只有 4 个方法（selectDocPage / updateStatusByIds /
    updateStatusMetaByIds / updateCharLengthById），无 customer_tags 路径；
    DocumentEntity 也没有此字段
  - 改动：
    1. `DocumentEntity` 加 `private String customerTags;`（LONGTEXT 存 JSON 字符串）
       或 `private List<String> customerTagsList;`（带 typeHandler 解析）
    2. `DocumentMapper.java` 加 `Map<String, List<String>> selectCustomerTagsByIds(@Param("ids") Set<String> ids);`
    3. `DocumentMapper.xml` 加 `<select>`：
       ```xml
       <select id="selectCustomerTagsByIds" resultType="map">
         SELECT id, customer_tags FROM document WHERE id IN
         <foreach collection="ids" item="id" open="(" close=")" separator=",">#{id}</foreach>
       </select>
       ```
    4. service 层包一层 JSON 解析（`JSON.parseArray(text, String.class)`，
       NULL → 空 List）
  - 验证：`DocumentMapperTest::testSelectCustomerTagsByIds`

### 11.3 Milvus 集合管理路径（P0）

- [ ] **§3.6 Java 不主动建 collection 与现网代码冲突**
  - 现状：`MilvusSearchService.java` L499 真实存在 `milvusClient.createCollection(createParam)`，
    虽然 L229 vectorSearch 注释说"读端禁止"，但代码本身存在
  - 改动 — 二选一：
    - **A（推荐，零侵入）**：保留该路径，但要求 createCollectionParam 与 Python schema
      严格对齐（含 customer_tag_kwd 字段 + `withMaxLength(128).withMaxCapacity(50)`，
      并加 INVERTED scalar index 与 `_scalar_index_params` 对齐）
    - **B（强约束）**：物理删除 Java 这段 createCollection 代码，所有 collection
      只由 Python ensure 创建；Java 启动时如果发现 collection 不存在，**报错退出**
      而不是建空集合
  - 验证：选 A 时新部署用 Java 直接起，confirm collection schema 含
    customer_tag_kwd

- [ ] **schemaCache thundering herd**
  - 现状：本文档 §5.3 给的 `collectionHasField` 在 60s 边界无锁并发拉
  - 改动：用 `ConcurrentHashMap.computeIfAbsent` + `Lazy<CompletableFuture<CachedSchema>>`
    或抽公共类 `FieldExistenceCache<KeyType>`（同时给 ES `indexHasField` 复用），
    边界时只有一个线程 RPC；拉失败时返 unknown 走「下推 + 兜底」**不要**
    「跳过 + 兜底」
  - 验证：JMeter 100 并发线程在 60s TTL 边界压测，确认 describeCollection
    RPC 只发 1 次

### 11.4 检索流程边界（P1）

- [ ] **stale chunk drop**
  - 现状：本文档 §5.3 兜底回灌：getByIds 返空 + MySQL doc 也查不到时
    `c.put("customer_tag_kwd", emptyList())` —— **错误**：这种 chunk 是
    已删 doc 的脏数据，不应该当作"未打标"召回
  - 改动：兜底回灌时，MySQL `doc2tags` 找不到的 chunk 直接从 chunks list
    drop（不要 put 空数组），并 `log.warn("stale chunk {} (doc {} missing in MySQL), dropped", chunkId, docId)`
  - 验证：人工 SQL DELETE 一个 doc 但保留 chunk index，检索后该 chunk 不出现

- [ ] **K_OVERFETCH=2 选择性极低时不够**
  - 现状：本文档 §5.3 K_OVERFETCH 默认 2
  - 改动：post-filter 后若 `chunks.size() < pageSize` 且原始 fusion 没 exhaust，
    触发二次召回（K_OVERFETCH ×2）；若仍不足返回 `has_more=false` + metric
    `customer_tags_overfetch_insufficient` 记数。响应 DTO 加一个
    `partial_result` 标志告知前端
  - 验证：fixture 命中率 1% 场景跑通

### 11.5 接口契约 nit（P2）

- [ ] **`RetrievalRequest.customerTags` 不带默认值**
  - 验证：单测 Gson 反序列化 `{}`（无该字段）后 `getCustomerTags() == null`
    （非空数组）

- [ ] **`rm_by_tags` body `tags` 字段语义随 `field` 切换**
  - 现状：方案让 `field=customer_tags` 时 body 的 `tags` 字段承载 customer_tag_kwd 值列表
  - 改动 — 二选一：
    - 保持现状（命名稍违和但向后兼容）
    - 引入新参数 `tag_values` 解耦命名（`tags` 旧调用方不动）
  - **建议保持现状**（与 zhouqs 的"和现有 tags 一致"原则匹配）；但在 SDK 文档
    + Java client 单测里强约束 body 拼装路径

- [ ] **删去本文档 §6.5 关于装饰器链的措辞**
  - 现状：原文提及"`@validate_request` 装饰器路径有隐式行为"，但实测
    `document_app.py` L724 `rm_by_tags` 函数**没有** `@validate_request` 装饰器
  - 改动：删除该错误描述，仅保留 `req.get('field', 'tags')` 必须显式默认值的强约束

