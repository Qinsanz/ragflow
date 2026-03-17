# 知识库 Tags 标签功能修改说明

## 一、修改概述

为了解决 `/api/v1/retrieval` 和 `v1/chunk/retrieval_test` 接口需要传递大量 `document_ids` 的问题，新增了 tags 标签筛选功能。

**筛选层级：**
- `kb_id`: 必传（路径参数或请求体）
- `tags`: 可选
- `doc_ids`: 可选
- tags 和 doc_ids 可以不传、传任意一个、或都传

---

## 二、核心类和方法

### 2.1 涉及的核心类

```
┌─────────────────────────────────────────────────────────────────────────┐
│                          核心类架构图                                    │
├─────────────────────────────────────────────────────────────────────────┤
│                                                                          │
│  ┌──────────────────────┐      ┌──────────────────────┐                 │
│  │   KnowledgebaseApp   │      │    DocumentApp       │                 │
│  │   (api/apps/kb_app.py)│     │ (api/apps/document_app.py)│            │
│  ├──────────────────────┤      ├──────────────────────┤                 │
│  │ • knowledge_graph()  │      │ • update_tags()      │                 │
│  │ • list_tags()        │      │ • bulk_update_tags() │                 │
│  └───────────┬──────────┘      └───────────┬──────────┘                 │
│              │                             │                             │
│              ▼                             ▼                             │
│  ┌──────────────────────┐      ┌──────────────────────┐                 │
│  │   SearchRetriever    │      │  DocMetadataService  │                 │
│  │  (rag/nlp/search.py) │      │ (api/db/services/    │                 │
│  ├──────────────────────┤      │  doc_metadata_service│                 │
│  │ • get_filters()      │      │   .py)               │                 │
│  │ • tag_query()        │      ├──────────────────────┤                 │
│  │ • all_tags()         │      │ • get_document_meta()│                 │
│  │ • all_tags_in_portion│      │ • batch_update_meta()│                 │
│  └───────────┬──────────┘      └───────────┬──────────┘                 │
│              │                             │                             │
│              ▼                             ▼                             │
│  ┌──────────────────────────────────────────────────────────┐           │
│  │              DocStoreConnection (Abstract)               │           │
│  │         (common/doc_store/doc_store_base.py)             │           │
│  ├──────────────────────────────────────────────────────────┤           │
│  │ • search() • update() • upsert() • get_filters()         │           │
│  └────────────────────┬─────────────────────────────────────┘           │
│                       │                                                  │
│         ┌─────────────┴─────────────┐                                   │
│         ▼                           ▼                                   │
│  ┌──────────────────┐      ┌──────────────────┐                         │
│  │ ESConnection     │      │ InfinityConnection│                        │
│  │ (rag/utils/es_conn│     │ (rag/utils/       │                        │
│  │  .py)            │      │  infinity_conn.py)│                        │
│  ├──────────────────┤      ├──────────────────┤                         │
│  │ • update()       │      │ • update()       │                         │
│  │ • search()       │      │ • search()       │                         │
│  │ • get_filters()  │      │ • equivalent_    │                         │
│  └──────────────────┘      │   condition_to_str│                        │
│                            └──────────────────┘                         │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 三、修改的文件和方法详解

### 3.1 `api/apps/kb_app.py` - 知识图谱接口

**修改位置：** 第 409-472 行

**方法：** `knowledge_graph(kb_id)`

```python
@manager.route('/<kb_id>/knowledge_graph', methods=['GET'])
@login_required
async def knowledge_graph(kb_id):
    """获取知识图谱，支持 tags 和 doc_ids 筛选

    筛选层级:
    - kb_id: 必传 (路径参数)
    - tags: 可选，tags 标签列表
    - doc_ids: 可选，文档 ID 列表
    - tags 和 doc_ids 可以不传、传任意一个、或都传
    """
    # 获取查询参数
    tags = request.args.get("tags", "")
    doc_ids = request.args.get("doc_ids", "")

    _, kb = KnowledgebaseService.get_by_id(kb_id)

    # 构建检索请求
    req = {
        "kb_id": [kb_id],
        "knowledge_graph_kwd": ["graph"]
    }

    # 解析并添加 doc_ids 过滤条件
    if doc_ids:
        req["doc_ids"] = [id.strip() for id in doc_ids.split(",") if id.strip()]

    # 解析并添加 tags 过滤条件
    if tags:
        tag_list = [tag.strip() for tag in tags.split(",") if tag.strip()]
        if tag_list:
            req["tag_kwd"] = tag_list

    # ...后续检索逻辑
```

**修改内容：**
- 新增 `tags` 和 `doc_ids` 查询参数解析
- 构建包含 `tag_kwd` 和 `doc_ids` 的检索请求

---

### 3.2 `api/apps/document_app.py` - 文档 Tags 更新

#### 3.2.1 `update_tags()` 方法

**修改位置：** 第 957-1020 行

```python
@manager.route("/update_tags", methods=["POST"])
@login_required
@validate_request("doc_id", "tags")
async def update_tags():
    req = await get_request_json()
    doc_id = req["doc_id"]
    tags = req["tags"]

    # 1. 更新 MySQL 中的文档 tags
    DocumentService.update_by_id(doc_id, {"tags": tags})

    # 2. 更新 ES/Infinity 中的文档元数据
    existing_meta = DocMetadataService.get_document_metadata(doc_id)
    existing_meta["tags"] = tags
    settings.docStoreConn.upsert([meta_doc], index_name, "")

    # 3. 【已修复】更新 chunk 中的 tag_kwd
    try:
        index_name = search.index_name(doc.kb.tenant_id)
        # 直接替换 tag_kwd（完整列表替换）
        settings.docStoreConn.update(
            {"doc_id": doc_id},
            {"tag_kwd": tags},  # 【修改点】原来是 {"remove":..., "add":...}
            index_name,
            doc.kb_id
        )
    except Exception as chunk_e:
        logging.error(f"Failed to update chunk tags for doc {doc_id}: {chunk_e}")
```

**修改内容：**
- **修复前:** `{"remove": {"tag_kwd": old_tags}, "add": {"tag_kwd": tags}}`
- **修复后:** `{"tag_kwd": tags}`（直接完整替换）

**修复原因:**
原 `add/remove` 逻辑只能处理单个元素的增删，而实际上传入的是完整的 tags 列表，需要整体替换。

#### 3.2.2 `bulk_update_tags()` 方法

**修改位置：** 第 1023-1135 行

```python
@manager.route("/bulk_update_tags", methods=["POST"])
@login_required
@validate_request("doc_ids", "tags")
async def bulk_update_tags():
    # ...参数校验...

    for doc_id in doc_ids:
        # 1. 计算新 tags（支持 set 模式和 add/remove 模式）
        if set_mode:
            new_tags = list(tags)
        else:
            new_tags = list(current_tags)
            if add_tags:
                new_tags.extend(add_tags)
            if remove_tags:
                new_tags = [t for t in new_tags if t not in remove_tags]

        # 2. 更新 MySQL
        DocumentService.update_by_id(doc_id, {"tags": new_tags})

        # 3. 更新 ES/Infinity 元数据
        existing_meta["tags"] = new_tags
        settings.docStoreConn.upsert([meta_doc], index_name, "")

        # 4. 【已修复】更新 chunk 中的 tag_kwd
        settings.docStoreConn.update(
            {"doc_id": doc_id},
            {"tag_kwd": new_tags},  # 【修改点】原来是 {"remove":..., "add":...}
            index_name,
            doc.kb_id
        )
```

---

### 3.3 `rag/utils/es_conn.py` - ES 连接修复

**修改位置：** 第 17 行

```python
# 修复前
import re
import json
import time

# 修复后
import logging  # 【新增】
import re
import json
import time
```

**修改原因：** 第 141 行使用了 `logging.debug()` 但未导入 logging 模块。

---

### 3.4 `rag/nlp/search.py` - 检索过滤器

**方法：** `get_filters(req)` (第 62-83 行)

```python
def get_filters(self, req):
    logging.debug(f"=== Search get_filters req: {req} ===")

    condition = dict()

    # 处理 kb_ids 和 doc_ids
    for key, field in {"kb_ids": "kb_id", "doc_ids": "doc_id"}.items():
        if key in req and req[key] is not None and req[key]:
            condition[field] = req[key]

    # 处理其他字段
    for key in ["knowledge_graph_kwd", "available_int", "entity_kwd",
                "from_entity_kwd", "to_entity_kwd", "removed_kwd"]:
        if key in req and req[key] is not None and req[key]:
            condition[key] = req[key]

    # 处理 tag_kwd（支持空列表过滤"无标签"的文档）
    if "tag_kwd" in req and req["tag_kwd"] is not None:
        if isinstance(req["tag_kwd"], list):
            condition["tag_kwd"] = req["tag_kwd"]
        else:
            condition["tag_kwd"] = req["tag_kwd"]

    return condition
```

**作用：** 将检索请求转换为 ES/Infinity 查询条件。

---

### 3.5 `rag/utils/infinity_conn.py` - Infinity 更新逻辑

**方法：** `update(condition, new_value, index_name, knowledgebase_id)` (第 465-585 行)

**关键处理逻辑：**

```python
def update(self, condition, new_value, index_name, knowledgebase_id):
    # ...获取表结构...

    for k, v in list(new_value.items()):
        # ...其他字段处理...

        elif self.field_keyword(k):  # tag_kwd 匹配此条件
            if isinstance(v, list):
                new_value[k] = "###".join(v)  # 列表转字符串存储
            else:
                new_value[k] = v

        # ...其他处理...

    # 执行更新
    table_instance.update(filter, new_value)
```

**作用：** Infinity 数据库中，`*_kwd` 字段（包括 `tag_kwd`）会被转换为 `###` 连接的字符串存储。

---

### 3.6 `rag/utils/es_conn.py` - ES 更新逻辑

**方法：** `update(condition, new_value, index_name, knowledgebase_id)` (第 307-399 行)

**关键处理逻辑：**

```python
def update(self, condition, new_value, index_name, knowledgebase_id):
    scripts = []
    params = {}

    for k, v in new_value.items():
        if k == "remove":
            # 处理删除逻辑
            continue
        if k == "add":
            # 处理添加逻辑
            continue

        # 直接替换字段值
        if isinstance(v, list):  # tag_kwd 是列表
            scripts.append(f"ctx._source.{k}=params.pp_{k};")
            params[f"pp_{k}"] = json.dumps(v, ensure_ascii=False)
        # ...其他类型处理...

    ubq = UpdateByQuery(index=index_name).using(self.es).query(bool_query)
    ubq = ubq.script(source="".join(scripts), params=params)
    ubq.execute()
```

**作用：** ES 中直接将 `tag_kwd` 列表作为 JSON 数组存储。

---

## 四、数据流程图

### 4.1 Tags 存储流程（文档解析时）

```
┌─────────────────────────────────────────────────────────────────────────┐
│                        Tags 存储流程（文档解析）                         │
└─────────────────────────────────────────────────────────────────────────┘

  ┌─────────────┐
  │ 文档上传/解析 │
  │ task_executor│
  └──────┬──────┘
         │ 1. 开始 chunk 处理
         ▼
  ┌─────────────────────────────────┐
  │ task_executor.py:301-308        │
  │ 从 DocMetadataService 读取 tags   │
  │ meta = DocMetadataService.      │
  │        get_document_metadata()  │
  └──────────────┬──────────────────┘
                 │
         ┌───────┴───────┐
         │ meta.tags ?   │
         └───────┬───────┘
            Yes  │  No
                 │       ┌─────────────────┐
                 │       │ doc["tag_kwd"]  │
                 │       │ 不设置 (空列表)  │
                 ▼       └─────────────────┘
         ┌─────────────┐
         │ doc["tag_kwd"]= meta.tags │
         └──────┬──────┘
                │ 2. 复制 doc 到每个 chunk
                ▼
         ┌─────────────────────────────┐
         │ upload_to_minio()           │
         │ d = copy.deepcopy(document) │
         │ d.update(chunk)             │
         └──────────────┬──────────────┘
                        │ 3. 添加其他字段
                        │ (important_kwd, question_kwd 等)
                        ▼
         ┌─────────────────────────────┐
         │ settings.docStoreConn.upsert│
         │ 写入 ES/Infinity             │
         └─────────────────────────────┘
```

---

### 4.2 Tags 更新流程

```
┌─────────────────────────────────────────────────────────────────────────┐
│                          Tags 更新流程                                   │
└─────────────────────────────────────────────────────────────────────────┘

  ┌─────────────┐
  │ POST /v1/   │
  │ document/   │
  │ update_tags │
  └──────┬──────┘
         │ {doc_id, tags}
         ▼
  ┌─────────────────────────────────┐
  │ document_app.py: update_tags()  │
  │ 1. 校验权限和参数                 │
  └──────────────┬──────────────────┘
                 │
                 ▼
         ┌───────────────────────────────┐
         │ 2. 更新 MySQL 文档表            │
         │ DocumentService.update_by_id( │
         │   doc_id, {"tags": tags})     │
         └──────────────┬────────────────┘
                        │
                        ▼
         ┌───────────────────────────────┐
         │ 3. 更新 ES/Infinity 文档元数据   │
         │ existing_meta = DocMetadata   │
         │   Service.get_document_meta() │
         │ existing_meta["tags"] = tags  │
         │ settings.docStoreConn.upsert()│
         └──────────────┬────────────────┘
                        │
                        ▼
         ┌───────────────────────────────┐
         │ 4. 更新 Chunk 中的 tag_kwd      │
         │ settings.docStoreConn.update( │
         │   {"doc_id": doc_id},         │
         │   {"tag_kwd": tags}, ←【直接替换】│
         │   index_name, kb_id)          │
         └──────────────┬────────────────┘
                        │
         ┌──────────────┴──────────────┐
         │                             │
         ▼                             ▼
  ┌─────────────┐              ┌─────────────┐
  │ ESConnection│              │InfinityConn │
  │ .update()   │              │ .update()   │
  └──────┬──────┘              └──────┬──────┘
         │                            │
         │ 列表→JSON 数组              │ 列表→"###"连接字符串
         │ ctx._source.tag_kwd=       │ table_instance.update(
         │   params.pp_tag_kwd        │   filter, new_value)
         └────────────────────────────┘
```

---

### 4.3 Tags 检索流程

```
┌─────────────────────────────────────────────────────────────────────────┐
│                          Tags 检索流程                                   │
└─────────────────────────────────────────────────────────────────────────┘

  ┌─────────────┐
  │ GET /v1/kb/ │
  │ {kb_id}/    │
  │ knowledge_  │
  │ graph       │
  │ ?tags=      │
  │   tag1,tag2 │
  └──────┬──────┘
         │
         ▼
  ┌─────────────────────────────────┐
  │ kb_app.py: knowledge_graph()    │
  │ tags = request.args.get("tags") │
  │ doc_ids = request.args.get(...) │
  └──────────────┬──────────────────┘
                 │
                 │ 构建检索请求
                 ▼
         ┌───────────────────────────────┐
         │ req = {                       │
         │   "kb_id": [kb_id],           │
         │   "knowledge_graph_kwd":      │
         │     ["graph"],                │
         │   "doc_ids": [...],           │
         │   "tag_kwd": ["tag1","tag2"]  │
         │ }                             │
         └──────────────┬────────────────┘
                        │
                        ▼
         ┌───────────────────────────────┐
         │ settings.retriever.search(    │
         │   req, index_name, [kb_id])   │
         └──────────────┬────────────────┘
                        │
                        ▼
         ┌───────────────────────────────┐
         │ search.py: get_filters(req)   │
         │ 构建查询条件                   │
         └──────────────┬────────────────┘
                        │
                        │ condition = {
                        │   "kb_id": [...],
                        │   "doc_ids": [...],
                        │   "tag_kwd": [...]
                        │ }
                        ▼
         ┌───────────────────────────────┐
         │ ESConnection / InfinityConn   │
         │ .search(condition)            │
         └──────────────┬────────────────┘
                        │
         ┌──────────────┴──────────────┐
         │                             │
         ▼                             ▼
  ┌─────────────┐              ┌─────────────┐
  │ ES:         │              │ Infinity:   │
  │ term 查询    │              │ equivalent_ │
  │ tag_kwd IN  │              │ condition_  │
  │ ["tag1"]    │              │ to_str()    │
  └─────────────┘              └─────────────┘
```

---

### 4.4 Infinity 查询条件转换

```
┌─────────────────────────────────────────────────────────────────────────┐
│                    Infinity 查询条件转换 (equivalent_condition_to_str)   │
└─────────────────────────────────────────────────────────────────────────┘

  condition = {"tag_kwd": ["tag1", "tag2"], "kb_id": ["kb1"]}

  ┌─────────────────────────────────────────────────────┐
  │ infinity_conn_base.py: equivalent_condition_to_str()│
  └─────────────────────────────────────────────────────┘
                           │
                           ▼
  ┌─────────────────────────────────────────────────────┐
  │ for k, v in condition.items():                      │
  │   if k == "tag_kwd" and isinstance(v, list):        │
  │     # 处理 tag_kwd 列表                              │
  │     for item in v:                                  │
  │       ft_cond = f"filter_fulltext('{k}', '{item}')" │
  │       like_cond = f"{k} LIKE '%{item}%'"            │
  │       cond.append(f"({ft_cond} OR {like_cond})")    │
  └─────────────────────────────────────────────────────┘
                           │
                           ▼
  最终 SQL 条件:
  (filter_fulltext('tag_kwd', 'tag1') OR tag_kwd LIKE '%tag1%')
  AND
  (filter_fulltext('tag_kwd', 'tag2') OR tag_kwd LIKE '%tag2%')
```

---

## 五、关键数据格式

### 5.1 存储格式对比

| 字段 | ES 存储格式 | Infinity 存储格式 |
|------|------------|-------------------|
| `tag_kwd` | `["tag1", "tag2"]` (JSON 数组) | `"tag1###tag2"` (字符串) |
| `important_kwd` | `["关键词 1", "关键词 2"]` | `"关键词 1###关键词 2"` |
| `question_kwd` | `["问题 1", "问题 2"]` | `"问题 1\n问题 2"` |

### 5.2 检索请求格式

```json
{
  "kb_id": ["71a7aa101fc911f186eeafe443aa8689"],
  "doc_ids": ["doc_id_1", "doc_id_2"],
  "tag_kwd": ["tag1", "tag2"],
  "knowledge_graph_kwd": ["graph"]
}
```

### 5.3 检索结果格式

```json
{
  "chunks": [
    {
      "chunk_id": "xxx",
      "doc_id": "xxx",
      "kb_id": "xxx",
      "tag_kwd": ["tag1", "tag2"],
      "content_with_weight": "...",
      "similarity": 0.95
    }
  ]
}
```

---

## 六、修复问题总结

### 6.1 已修复的问题

| 问题 | 文件 | 修复内容 | 状态 |
|------|------|----------|------|
| `knowledge_graph` 不支持 tags 筛选 | `api/apps/kb_app.py` | 新增 tags/doc_ids 参数解析 | ✅ |
| `logging` 未定义 | `rag/utils/es_conn.py` | 添加 `import logging` | ✅ |
| `update_tags` tag_kwd 更新失败 | `api/apps/document_app.py` | 改用直接替换而非 add/remove | ✅ |
| `bulk_update_tags` tag_kwd 更新失败 | `api/apps/document_app.py` | 改用直接替换而非 add/remove | ✅ |
| ES update 条件匹配失败 | `rag/utils/es_conn.py` | `kb_id` 改为列表格式（因为 ES 中存储的是列表） | ✅ |

### 6.2 修复详情：ES update 的 kb_id 条件匹配问题

**问题根因**：ES 的 `update()` 方法中，`condition["kb_id"]` 被设置为字符串，但 ES 中存储的 `kb_id` 是列表格式（如 `["kb_id_value"]`）。

**修复内容**：
```python
# 修复前
condition["kb_id"] = knowledgebase_id  # 字符串

# 修复后
condition["kb_id"] = [knowledgebase_id]  # 列表，与存储格式一致
```

**影响**：修复前，ES 的 `term` 查询无法匹配到任何文档，导致 `update_tags` API 虽然返回成功，但实际上 chunk 的 `tag_kwd` 没有被更新。

### 6.3 待验证的功能

1. 更新 tags 后，检索接口能否正确返回带 tags 的 chunk
2. 空 tags 列表 (`[]`) 能否正确过滤出无标签的文档
3. Infinity 和 ES 两种存储引擎下的行为一致性

---

## 七、测试命令

### 7.1 更新文档 Tags

```bash
# 单个文档更新 tags
curl -X POST 'http://localhost:9380/v1/document/update_tags' \
  -H 'Content-Type: application/json' \
  -d '{
    "doc_id": "b70c3afb20fc11f195ee2cfee2e338d5",
    "tags": ["产品编码", "牌价管理"]
  }'

# 批量更新 tags
curl -X POST 'http://localhost:9380/v1/document/bulk_update_tags' \
  -H 'Content-Type: application/json' \
  -d '{
    "doc_ids": ["doc_id_1", "doc_id_2"],
    "tags": ["tag1", "tag2"]
  }'
```

### 7.2 检索测试

```bash
# 按 tags 检索
curl -X POST 'http://localhost:9380/v1/chunk/retrieval_test' \
  -H 'Content-Type: application/json' \
  -d '{
    "kb_id": "71a7aa101fc911f186eeafe443aa8689",
    "tags": ["产品编码"],
    "question": "牌价管理"
  }'
```

### 7.3 知识图谱测试

```bash
# 带 tags 筛选的知识图谱
curl 'http://localhost:9380/v1/kb/71a7aa101fc911f186eeafe443aa8689/knowledge_graph?tags=tag1,tag2&doc_ids=id1,id2'
```

---

## 八、文件清单

| 文件路径 | 修改类型 | 说明 |
|----------|----------|------|
| `api/apps/kb_app.py` | 新增功能 | knowledge_graph 支持 tags/doc_ids |
| `api/apps/document_app.py` | Bug 修复 | update_tags/bulk_update_tags 修复 |
| `rag/utils/es_conn.py` | Bug 修复 | 添加 logging 导入 |
| `web/src/services/knowledge-service.ts` | 新增功能 | getKnowledgeGraph 支持 params |

---

## 九、注意事项

1. **Tags 更新不会触发文档重新解析**：更新 tags 后，直接更新 ES/Infinity 中的 `tag_kwd` 字段，无需重新解析文档。

2. **空 Tags 处理**：如果需要过滤"无标签"的文档，可以传空列表 `tags=[]`，系统会查询 `tag_kwd IS NULL OR tag_kwd = ''`。

3. **Infinity 存储限制**：Infinity 中 `tag_kwd` 会被转换为 `###` 连接的字符串，查询时会自动转换回来。

4. **ES/Infinity 一致性**：两种存储引擎的查询逻辑已统一，行为应该一致。
