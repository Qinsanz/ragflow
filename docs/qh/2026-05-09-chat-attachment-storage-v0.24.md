# RAGFlow v0.24 对话附件（Chat Upload）存储完整说明

> **目的**：彻底澄清 RAGFlow 原生 chat 界面里"上传文件"功能的端到端实现。本文档基于 `main_qh` 分支代码 + 192.168.0.234 部署实例的实证验证（MySQL + MinIO + HTTP 日志三方对账）。
>
> **结论先行**：chat 对话里上传的文件 **不进任何知识库（KB）**，不写 `document` / `file` / `file2document` 任何 MySQL 表，仅以 UUID 形式存入用户个人 MinIO bucket，并通过 `conversation.message` JSON 字段里嵌套的 `files` 数组维持软关联；每轮提问时**现场 parse 全文塞 LLM 上下文**，不参与检索。
>
> **作者**: zhouqs / Claude（经实测对账后纠正初版错误结论）
> **验证日期**: 2026-05-09
> **代码版本**: main_qh @ 8eda55dce（含本地修改）

---

## 一、调用链总览

```
[前端] chat 拖拽/粘贴上传
    │
    │   (chat.tsx → useChatRequest)
    ▼
POST /v1/document/upload_info        ⚠️ 注意：API 路径名是 upload_info
    │   FormData: file=<binary>, conversation_id=<id>（实际后端不读）
    ▼
api/apps/document_app.py:1578  upload_info()
    │
    ▼
api/db/services/file_service.py:715  FileService.upload_info(user_id, file, url=None)
    │
    │   1. read_potential_broken_pdf(blob)  # 仅 PDF 修复
    │   2. location = uuid4()
    │   3. FileService.put_blob(user_id, location, blob)
    │
    ▼
api/db/services/file_service.py:665  FileService.put_blob(user_id, location, blob)
    │
    ▼
settings.STORAGE_IMPL.put(f"{user_id}-downloads", location, blob)
    │
    ▼
[MinIO bucket]  {user_id}-downloads/{uuid}  ← 物理终点
    │
    ▼
返回 JSON metadata: {id, name, size, extension, mime_type, created_by, created_at, preview_url}
    │
    ▼
[前端] 把 metadata 塞进下一条用户 message 的 files 数组
    │
    ▼
POST /v1/conversation/completion (messages[-1].files[*])
    │
    ▼
api/apps/conversation_app.py:201  conv.message = deepcopy(req["messages"])
api/apps/conversation_app.py:250  ConversationService.update_by_id(conv.id, conv.to_dict())
    │
    ▼
[MySQL] conversation.message LONGTEXT  ← JSON 序列化保存（含 files 数组）
```

**关键点**：
- 接口 URL 是 `/document/upload_info`，**不是** `/document/upload_and_parse`。
- 前端 `web/src/utils/api.ts:118` 把这个 URL 取了一个误导性的 JS 变量名 `upload_and_parse`，导致初版纸面分析直接看错路由。
- 真正的 `/document/upload_and_parse` 端点 (`api/apps/document_app.py:1018`) 调用的 `doc_upload_and_parse(...)` 是另一条路径，**chat 上传完全不走这条**。它的设计意图是把外部对话（API4Conversation）的附件落入 KB——chat UI 不调用。

---

## 二、HTTP 接口

### 2.1 路由定义

`api/apps/document_app.py:1578-1585`

```python
@manager.route("/upload_info", methods=["POST"])
@login_required  # 隐式由 manager.before_request 注入
async def upload_info():
    files = await request.files
    file = files['file'] if files and files.get("file") else None
    try:
        return get_json_result(
            data=FileService.upload_info(
                current_user.id, file, request.args.get("url")
            )
        )
    except Exception as e:
        return server_error_response(e)
```

注意：

- **`conversation_id` 表单字段虽然由前端传入，但后端这里完全不使用**——也就是说服务端**不知道**这个 blob 属于哪个 conversation
- 兼容 `?url=...` 参数（走 crawl4ai 抓网页转 PDF/HTML 的分支，本文不展开）

### 2.2 服务函数

`api/db/services/file_service.py:715-772`

```python
@staticmethod
def upload_info(user_id, file, url: str | None = None):
    def structured(filename, filetype, blob, content_type):
        nonlocal user_id
        if filetype == FileType.PDF.value:
            blob = read_potential_broken_pdf(blob)
        location = get_uuid()
        FileService.put_blob(user_id, location, blob)
        return {
            "id": location,
            "name": filename,
            "size": sys.getsizeof(blob),
            "extension": filename.split(".")[-1].lower(),
            "mime_type": content_type,
            "created_by": user_id,
            "created_at": time.time(),
            "preview_url": None,
        }

    if url:
        # crawl4ai 路径：抓网页转 PDF/HTML 后走相同 structured() 落盘
        ...

    DocumentService.check_doc_health(user_id, file.filename)
    return structured(file.filename, filename_type(file.filename), file.read(), file.content_type)
```

**这条路径做的全部事：**
1. `file.read()` 把整个文件读进内存（**非流式**）
2. PDF 走一道 `read_potential_broken_pdf` 修复
3. 生成 UUID
4. `STORAGE_IMPL.put(f"{user_id}-downloads", uuid, blob)` 上 MinIO
5. 返回元数据 dict 给前端

**这条路径不做的事：**
- ❌ 不切块（chunk）
- ❌ 不嵌入向量（embedding）
- ❌ 不写 ES/Infinity/Milvus 索引
- ❌ 不写 MySQL `document` 表
- ❌ 不写 MySQL `file` 表
- ❌ 不写 MySQL `file2document` 表
- ❌ 不关联任何 KB
- ❌ 不关联 conversation_id（服务端不读）

---

## 三、物理存储

### 3.1 MinIO bucket 命名

`api/db/services/file_service.py:660-667`

```python
@staticmethod
def get_blob(user_id, location):
    bname = f"{user_id}-downloads"
    return settings.STORAGE_IMPL.get(bname, location)

@staticmethod
def put_blob(user_id, location, blob):
    bname = f"{user_id}-downloads"
    return settings.STORAGE_IMPL.put(bname, location, blob)
```

| 字段 | 取值 |
|---|---|
| bucket | `{user_id}-downloads`（每个用户一个独立 bucket） |
| object key | `get_uuid()` 生成的 UUID（仅 UUID，无文件名、无后缀） |
| 元数据 | 不写 MinIO 自定义 metadata，仅靠返回的 JSON 维持 |

### 3.2 实证（192.168.0.234 部署实例，2026-05-09 16:00 验证）

```bash
docker exec ragflow-minio mc ls --recursive local/b388be82396511f18ffae16917711646-downloads/
# [2026-04-28 14:01:29 UTC] 160KiB STANDARD c120a862430a11f1b2896b7414530762
# [2026-04-29 10:19:37 UTC] 160KiB STANDARD ecdb06f043b411f181c0ad06f141c33e
# [2026-05-09 07:58:57 UTC]  19MiB STANDARD ee384e024b7c11f18b1d59049ec76879  ← 当次实测上传
```

- bucket 名 `b388be82396511f18ffae16917711646-downloads` = `{zhouqs 的 user_id}-downloads`
- object key `ee384e024b7c11f18b1d59049ec76879` = 上传时返回的 UUID
- 时间戳 `07:58:57 UTC` = 北京时间 `15:58:57`，与 HTTP 日志 `POST /v1/document/upload_info 200` 完全对齐

### 3.3 隔离性

| 维度 | 隔离强度 |
|---|---|
| 用户间隔离 | ✅ 强：bucket 路径前缀完全分离，不同 user_id 看不到对方的 |
| 同用户跨会话 | ❌ **不隔离**：同一用户在 N 个 conversation 里上传的所有文件**共用一个 bucket**（混在一起，UUID 命名） |
| 同用户跨 KB | ✅ 强：和 KB 各自的 bucket（用 kb_id 命名）完全分离，不会混入 KB 数据 |
| Bucket 访问控制 | ❌ **依赖 security-by-obscurity**：bucket 本身无 ACL，只要知道 `(user_id, uuid)` 就能 `get_blob`。UUID 是 uuid4（≈122 bit 熵），实践上猜不出，但理论上仍是弱保护 |

---

## 四、数据库存储（关键事实：基本上"什么都不写"）

### 4.1 上传阶段写入

| 表 | 是否写入 | 备注 |
|---|---|---|
| `document` | ❌ 不写 | 与 KB 文档完全隔离 |
| `file` | ❌ 不写 | 与文件管理模块完全隔离 |
| `file2document` | ❌ 不写 | 无 file ↔ document 关联 |
| `conversation` | ❌ 上传阶段不写 | 仅在后续提问 `/completion` 时才把 message 数组刷新进 `message` 字段 |
| `dialog` | ❌ 不写 | dialog 不知道这个文件存在 |
| MinIO | ✅ 写一份 blob | 唯一的物理写入 |

### 4.2 提问阶段写入

`/completion` 端点在 `api/apps/conversation_app.py:201/250`：

```python
conv.message = deepcopy(req["messages"])           # 整条 messages 数组覆盖进 message 字段
...
ConversationService.update_by_id(conv.id, conv.to_dict())  # 持久化
```

**所以文件 metadata 是在用户首次发问触发 `/completion` 时，才作为 `messages[-1].files` 数组的一部分被序列化进 `conversation.message` 字段（LONGTEXT JSON）。**

### 4.3 实测：完整 message 字段结构

实际从 MySQL 取出的 `conversation.message` 内容（缩进格式化）：

```json
[
  {
    "role": "assistant",
    "content": "你好！我是你的助理，有什么可以帮到你的吗？",
    "id": "a42e23b2-62fe-49a4-bf52-f5aa9f611308",
    "conversationId": "1986564598984481ae2985a04a2f7359"
  },
  {
    "id": "10451570-9b52-4fdd-85de-f32b276eac92",
    "role": "user",
    "content": "文件里面说的啥",
    "conversationId": "1986564598984481ae2985a04a2f7359",
    "files": [
      {
        "id": "ee384e024b7c11f18b1d59049ec76879",
        "created_by": "b388be82396511f18ffae16917711646",
        "name": "ANSI-API 推荐规程 571.pdf",
        "size": 20238256,
        "extension": "pdf",
        "mime_type": "application/pdf",
        "preview_url": null,
        "created_at": 1778313537.1907067
      }
    ]
  },
  {
    "role": "assistant",
    "content": "<think>...用户提供的文件是 ANSI/API 推荐实践 571...</think>...",
    ...
  }
]
```

**关键观察**：
- `files` 数组挂在**那条 user 消息**上，不是 conversation 顶层属性
- LLM 在 `<think>` 段落里明确"看到了"文件全文 → 印证了"现场 parse + 注塞 prompt"的事实

### 4.4 没有任何关联表

```sql
SELECT TABLE_NAME, COLUMN_NAME 
FROM information_schema.COLUMNS 
WHERE TABLE_SCHEMA='rag_flow' 
  AND (COLUMN_NAME LIKE '%file%' OR COLUMN_NAME LIKE '%attach%');
```

返回**唯一一行**：`file2document.file_id`——这是**文件管理模块**（左侧"文件"菜单挂载到 KB）的引用，与 chat 上传无关。

整个 schema 中**不存在**：
- `chat_attachment` / `conversation_attachment`
- `conversation_file`
- `user_blob_index` / `user_uploads`
- 任何 conversation_id ↔ blob_uuid 的外键关系

**所有"文件↔会话"链接，全部通过 `conversation.message` JSON 字段里嵌的 files 数组维持。**

---

## 五、文件如何参与对话（提问时的现场 parse）

### 5.1 调用链

```
POST /v1/conversation/completion
    │
    ▼
async_chat(dia, msg, ...)   in dialog_service.py
    │
    │   msg = req["messages"]
    │
    ▼
dialog_service.py:211 / 505  if "files" in messages[-1]:
    │
    ▼
split_file_attachments(messages[-1]["files"], raw=True/False)   dialog_service.py:284
    │
    ▼
FileService.get_files(files, raw=...)   file_service.py:774
    │
    │   for file in files:
    │       if image: return base64
    │       else: FileService.parse(name, get_blob(created_by, id), ...)
    │
    ▼
text_attachments + image_attachments
    │
    ▼
"\n\n".join(text_attachments) → 拼进 prompt → 喂给 LLM
```

### 5.2 关键函数

`api/db/services/file_service.py:774-796`

```python
@staticmethod
def get_files(files, raw=False, layout_recognize=None):
    if not files:
        return []
    exe = ThreadPoolExecutor(max_workers=5)
    threads = []
    imgs = []
    for file in files:
        if file["mime_type"].find("image") >= 0:
            if raw:
                imgs.append(FileService.get_blob(file["created_by"], file["id"]))
            else:
                threads.append(exe.submit(image_to_base64, file))
            continue
        threads.append(exe.submit(
            FileService.parse,
            file["name"],
            FileService.get_blob(file["created_by"], file["id"]),
            True,
            file["created_by"],
            layout_recognize,
        ))
    if raw:
        return [th.result() for th in threads], imgs
    return [th.result() for th in threads]
```

每次提问时：

1. 从 `files[i].created_by` + `files[i].id` 拼出 MinIO 路径
2. `STORAGE_IMPL.get(...)` 拉出整个 blob
3. `FileService.parse(...)` 调 deepdoc 等 parser 把整篇 PDF 转成纯文本
4. 拼接为 `attachments` 字符串塞进 LLM prompt

### 5.3 影响

| 维度 | 表现 |
|---|---|
| 检索召回 | ❌ **完全不参与**。文件不入 ES/Infinity/Milvus 索引，PageRank 看不见它，业务 KB 检索结果中**永远不会**出现这个文件的 chunk |
| LLM 上下文消耗 | ⚠️ **每轮整篇全文塞进 prompt**。19MB PDF parse 后可能几十万 token，单次就可能超 LLM context window |
| Parse 缓存 | ❌ **没有缓存**。同一个文件在第 N 轮提问时还会被重新拉取 + 重新 parse，CPU 浪费 |
| Token 费用 | ⚠️ **线性累积**。第 N 轮 prompt 里依然带着完整文件文本，按 token 计费的 API 成本随轮数线性增加 |
| 多轮记忆 | ⚠️ 取决于前端：**只要前端在下一轮 messages 数组里继续带 files 字段**，文件就还在；前端不带就消失。这是前端策略问题，不是后端策略 |

---

## 六、生命周期与孤儿数据

### 6.1 写入路径

只有一个写入点：`/document/upload_info` → `put_blob`。

### 6.2 删除路径

| 触发 | 是否删 MinIO blob | 是否删 message 中的 files JSON |
|---|---|---|
| 用户在 chat UI 删除该消息 | ❌ 不删 blob | ✅ message JSON 更新（取决于前端实现） |
| 删除整个 conversation | ❌ **不删 blob** | ✅ conversation 行删除 → message JSON 一起没 |
| 删除 dialog | ❌ 不删 blob | ✅ 级联删除 conversation |
| 删除用户 | ❌ **不删 blob**（除非有专门的清理脚本） | ✅ |
| 文件管理 UI 删除 | ❌ 不影响（chat 上传压根不在文件管理模块） | — |
| 定时任务清理 | ❌ **不存在**（搜遍代码无定时清理 chat 上传 blob 的逻辑） | — |

### 6.3 孤儿 blob 累积

> ⚠️ **这是一个真实存在的运维风险**：MinIO 的 `{user_id}-downloads/` bucket 会**只增不减**，长期使用会持续增长直到磁盘耗尽。

**孤儿条件**：MinIO 里有 blob，但所有引用它的 `conversation.message` JSON 都已删除或被改写。

**典型场景**：
1. 用户上传一个 50MB 文件
2. 删除这个 conversation
3. 此时 conversation 行删除 → message JSON 没了 → 没有任何记录知道这个 blob 还存在
4. blob 永远留在 MinIO 占用 50MB

**清理思路（需自行编写脚本）**：

```python
# 伪代码
def cleanup_orphan_blobs(user_id):
    # 1. 列出 MinIO 的 {user_id}-downloads/ 所有 object key
    minio_keys = set(mc.ls(f"{user_id}-downloads/"))

    # 2. 扫所有 conversation.message JSON，提取 files[*].id
    referenced = set()
    for conv in Conversation.where(message_contains_files):
        for msg in json.loads(conv.message):
            for f in msg.get("files", []):
                if f["created_by"] == user_id:
                    referenced.add(f["id"])

    # 3. 差集 = 孤儿
    orphans = minio_keys - referenced

    # 4. 删除（建议先 dry-run，加 mtime > 7 天保护）
    for key in orphans:
        mc.rm(f"{user_id}-downloads/{key}")
```

### 6.4 重复上传

同一个用户上传**两次相同文件**：
- 不去重，分别生成两个新 UUID，两份 blob 各占空间
- 没有 `content_hash` 校验机制（与 `FileService.upload_document` 的常规 KB 上传不同）

### 6.5 替代路径的级联删除验证（给 v2.5 方案参考）

> 目的：v2.5 方案如果让 chat 附件改走 `/upload_and_parse` → 落 KB 文档（`_conv_attachments_` 等隔离库），需要确认调标准删除接口能否级联清 MinIO，否则清理流程要手动补 MinIO delete 一步。
>
> **结论**：✅ **会级联清**，5 个位置全部 0 残留，**不需要在清理流程里手动调 MinIO delete**。

#### 验证执行（2026-05-09，192.168.0.234 实例）

测试目标文档：

| 字段 | 值 |
|---|---|
| `document.id` | `b24dd5184b7911f18b1d59049ec76879` |
| `document.kb_id` | `d628f0c2451f11f19a72d7959e6cab27` |
| `document.location` | `api571-graphrag-demo-修改清单-v2.md` |
| `file.id`（关联） | `b250a61c4b7911f18b1d59049ec76879` |
| `file.source_type` | `knowledgebase` |
| MinIO blob | `d628f0c2451f11f19a72d7959e6cab27/api571-graphrag-demo-修改清单-v2.md`（8.5 KiB） |

**Pre-check**：document/file2document/file/MinIO 四样齐全。

**触发命令**：

```bash
curl -s -X POST http://127.0.0.1:39080/v1/document/rm \
  -H "Content-Type: application/json;charset=UTF-8" \
  -H "Authorization: <session-token>" \
  --data-raw '{"doc_id":["b24dd5184b7911f18b1d59049ec76879"]}'
# {"code":0,"data":true,"message":"success"}
```

**Post-check 结果**：

| 位置 | 删除前 | 删除后 |
|---|---|---|
| MySQL `document` | 1 行 | **0 行** ✅ |
| MySQL `file2document` | 1 行 | **0 行** ✅ |
| MySQL `file` | 1 行 | **0 行** ✅ |
| MinIO blob | 8.5 KiB 存在 | **`Object does not exist`** ✅ |
| ES `ragflow_<tenant>` chunks | 索引中 | **`hits.total.value=0`** ✅ |

#### 级联清理的代码闸口

`api/db/services/file_service.py:692-698`

```python
f2d = File2DocumentService.get_by_document_id(doc_id)
deleted_file_count = 0
if f2d:
    deleted_file_count = FileService.filter_delete(
        [File.source_type == FileSource.KNOWLEDGEBASE, File.id == f2d[0].file_id]
    )
File2DocumentService.delete_by_document_id(doc_id)
if deleted_file_count > 0:
    settings.STORAGE_IMPL.rm(b, n)   # ⬅ MinIO 删除点（仅这一处）
```

**MinIO blob 被删，必须同时满足**：

1. `file2document` 表有该 doc_id 的关联行
2. 关联的 `file` 行存在，且 `source_type == 'knowledgebase'`
3. `filter_delete` 实际删到（返回 count > 0）

#### 标准上传路径天然满足

`/upload_and_parse` → `FileService.upload_document` → 自动调 `add_file_from_kb` 写 file 行 + 写 file2document 关联，三个条件**全部默认成立**。

| v2.5 方案路径 | 是否级联清 |
|---|---|
| 走 `/upload_and_parse` 上传 chat 附件到隔离 KB | ✅ 写入 file + file2document |
| 调 `/v1/document/rm` 删除附件文档 | ✅ MinIO 自动跟着删 |
| 调 `/v1/document/rm_by_tags` 按 tag 批量清 | ✅ 内部最终也调 `FileService.delete_docs` |

**所以 v2.5 §9 清理流程不需要"手动调 MinIO delete"那一步。**

#### ⚠️ 4 个会破坏级联的陷阱（v2.5 文档需 explicit 写清楚）

避免之后 Java 端、运维或迁移脚本误踩：

1. **绕过 API 直接 SQL 删除 `document` 行**（手写 DELETE / ORM 直删）
   → ❌ MinIO 不删 → 立刻产生孤儿
2. **手动改 `file.source_type`**（例如改成 `'local'` 或其他）
   → ❌ `filter_delete` 命中不到 → MinIO 不删
3. **删除顺序错乱**（先删 `file2document` 再删 `document`）
   → ❌ `f2d` 取不到 → MinIO 不删
4. **doc 通过非标准路径创建**（自定义 SDK 直接 `INSERT INTO document`，不写 file 行）
   → 没有 file/file2document 配套 → 删除时 cascade 不触发 → MinIO 不删

> 推论：v2.5 方案的所有"chat 附件入库"代码路径**必须强制走 `FileService.upload_document`**（或顶层 `/upload_and_parse`），不能为了"省两表写入"而短路。

---

## 七、内存与大文件行为

### 7.1 上限链路

| 闸口 | 配置 | 行为 |
|---|---|---|
| Quart 层 | `MAX_CONTENT_LENGTH=268435456`（256MB，main_qh 已上调） | 超过直接 413 拒绝，请求进不来后端 |
| Python 层 | `file.read()` 整文件入内存 | 1× 文件大小内存占用 |
| PDF 修复 | `read_potential_broken_pdf(blob)` | 可能产生临时副本，峰值 ≤ 2× |
| MinIO 上传 | `STORAGE_IMPL.put(...)` | 一次性发送 |

### 7.2 上传阶段开销

仅做 read + (PDF) 修复 + put MinIO，**不切块、不嵌入**，所以：

- **CPU**：低，仅 PDF 修复有非零开销
- **内存峰值**：约 1–2× 文件大小
- **耗时**：主要受 MinIO put 速度和 PDF 修复影响。日志实测 19MB PDF 约 0.6 秒

### 7.3 提问阶段开销（真正的痛点）

每次提问触发：

1. `get_blob` 从 MinIO 拉 19MB → 内存 1×
2. `FileService.parse` 调 deepdoc 解析（PDF：OCR + layout） → 内存峰值可能 3–5×
3. 拼接 `attachments` 字符串 → 内存 1× 文本量
4. LLM API 调用 → token 费用 ≈ 全文 token 数

**每轮都重复 1–4**。10 轮对话 = 10 次重 parse + 10 倍 token 费用。

### 7.4 LLM context 风险

19MB PDF 解析后纯文本约 100k–500k token（取决于密度）：
- DeepSeek-V3 max context 64k → **第 1 轮就直接报错或被截断**
- Claude Sonnet 4 max 200k → 可以放下，但单次费用很高
- GPT-4o max 128k → 可能放不下完整文档

实战中这是大文件的**真实瓶颈**，不是 KB 污染、不是磁盘空间。

### 7.5 截断机制：先丢尾巴，不做检索

> ⚠️ **重要事实**：超出 LLM context 后系统**不报错**，而是**静默截断 prompt 头部保留尾部** —— 这意味着大文件的"末尾内容"会被悄悄丢弃，用户无感知。

#### 7.5.1 拼装与截断的完整链路

`api/db/services/dialog_service.py:505-510` + `:652` + `:657`

```python
# ① 把 chat 附件全文 join 起来
attachments_ = "\n\n".join(text_attachments)

# ② 整段塞进系统消息末尾（不是检索召回的 chunks！）
msg = [{"role": "system",
        "content": prompt_config["system"].format(**kwargs) + attachments_}]
msg.extend([...对话历史...])

# ③ 超长就截断
used_token_count, msg = message_fit_in(msg, int(max_tokens * 0.95))
```

注意：`attachments_`（带下划线）= **附件全文文本**，与 `attachments`（不带下划线，行 498/504）不同——后者是 doc_id 列表，用于约束 KB 检索 scope。**两者完全不同的机制，名字相近极易混淆。**

#### 7.5.2 截断算法 `message_fit_in`

`rag/prompts/generator.py:66-100`

```python
def message_fit_in(msg, max_length=4000):
    c = count()
    if c < max_length:
        return c, msg                                  # ① 没超 → 不动

    msg_ = [m for m in msg if m["role"] == "system"]
    if len(msg) > 1:
        msg_.append(msg[-1])                           # ② 超了 → 只留 system + 最后一条
    msg = msg_
    c = count()
    if c < max_length:
        return c, msg

    ll  = num_tokens_from_string(msg_[0]["content"])   # system 长度
    ll2 = num_tokens_from_string(msg_[-1]["content"])  # 最后一条长度
    if ll / (ll + ll2) > 0.8:
        # ③ system 占主导（>80%）→ 把 system 尾巴砍掉
        m = msg_[0]["content"]
        m = encoder.decode(encoder.encode(m)[: max_length - ll2])
        msg[0]["content"] = m
        return max_length, msg
    # ④ 否则把最后一条尾巴砍掉
    m = msg_[-1]["content"]
    m = encoder.decode(encoder.encode(m)[: max_length - ll2])
    msg[-1]["content"] = m
    return max_length, msg
```

**核心机制**：

- 截断方式 = `encode → 切片 [:max_length-ll2] → decode` —— **保前段，丢尾段**
- 没有相关性排序、没有摘要、没有滑动窗口、**没有任何检索/召回**
- 大文件被塞进 system message 后，因为 system 占主导（路径 ③），**砍的是 system 的尾巴**——也就是附件文本的尾段

#### 7.5.3 实际后果（按文件大小推演）

假设 `max_tokens=128k`（如 GPT-4o），`max_length = 128k × 0.95 ≈ 121k`：

| 文件 parse 后 token 量 | 实际进 LLM 的内容 | 用户能问到末尾吗 |
|---|---|---|
| 5k tokens（~20KB 文本） | 完整保留 | ✅ 可以 |
| 50k tokens（~200KB 文本） | 完整保留 | ✅ 可以 |
| 200k tokens（~800KB 文本，约 19MB PDF） | 仅前 ~121k tokens | ❌ 末尾 ~80k tokens 被丢弃 |
| 500k tokens（~2MB 文本，大型 PDF） | 仅前 ~121k tokens | ❌ 末尾 ~380k tokens 被丢弃 |
| 几百兆 PDF（理论） | HTTP 层 413，进不来 | — |

#### 7.5.4 "精确检索大文件"在 chat 附件上**不存在**

| 你想做的 | chat 附件能做？ | 原因 |
|---|---|---|
| 上传 200MB PDF，问"最后一章讲了什么" | ❌ | 末尾被砍 |
| 上传后召回最相关段落 | ❌ | 没切块、没向量、没入索引 |
| 上传后做 RAG（检索增强生成） | ❌ | 整篇当 system prompt，不参与 retriever |
| 多文件交叉问答 | ❌ | 多文件 `\n\n` 拼一起后整体被截断，越长越只剩第一个 |
| 上传 < 10MB 文本/小 PDF | ✅ | 没超 `max_tokens × 0.95` 就完整保留 |

#### 7.5.5 想要"精确检索大文件"——必须改走 KB 路径

唯一办法：**走 `/upload_and_parse`**（即标准 KB 上传），让文件进入：

1. **切块**（`chunk_token_num` 默认 512）
2. **向量化**（embedding）
3. **入 ES/Milvus 索引**
4. 提问时走 `retriever.retrieval(...)` → 向量 + BM25 + rerank → 只召回**最相关的几个 chunks**

这才是"精确检索"。**chat 附件的 `/upload_info` 路径完全不走这条**——它是为"小文件 + 临时单轮对话"设计的，不是为大文件知识检索设计。

> 这也是为什么 v2.5 方案"让 chat 附件改走 `/upload_and_parse` 进 `_conv_attachments_` 隔离 KB"是**正确方向**——把文件搬进检索管线，是解决大文件精确召回的唯一办法。

---

## 八、对照表：v0.24 真实表现

| 维度 | 实际行为 |
|---|---|
| 是否进 KB | ❌ **不进**任何 KB |
| 物理存储 | ✅ 用户个人 `{user_id}-downloads/` MinIO bucket |
| MySQL 写入 | ❌ 上传阶段零写入；提问阶段 metadata 进 `conversation.message` JSON |
| 检索召回 | ❌ 不参与 KB 检索；以全文形式直接塞 LLM 上下文 |
| chat-scope 隔离 | ✅ **天然隔离**（物理上就和 KB 分开） |
| 同用户跨会话隔离 | ❌ 同一用户的所有上传混在同一 bucket |
| 多轮内引用 | 取决于前端是否在下一轮 messages 中继续带 files |
| 多轮性能 | ⚠️ 每轮重新 parse + 重新塞 prompt，**无缓存** |
| 大文件痛点 | ⚠️ **LLM context 爆炸 + 每轮重复 parse + token 费用累积**（不是污染、不是磁盘） |
| 持久化 | ⚠️ blob 永久留存，**无清理机制**，孤儿化后只能手动清理 |
| 安全模型 | ⚠️ Bucket 无 ACL，仅靠 UUID 不可猜（uuid4 ≈ 122bit 熵）做事实上的隔离 |

---

## 九、给 Java 检索接口对接方的提示

如果 Java 端要复用这套机制对接 chat 附件：

1. **不要假设附件会出现在 KB 文档列表里**——它不在
2. **不要假设可以通过文档 ID 召回附件 chunk**——它没入索引
3. 如果要让 Java 端"看见"附件：必须读 `conversation.message` JSON，提取 `files[].id` + `files[].created_by`，调 MinIO `{created_by}-downloads/{id}` 取 blob 自行 parse
4. 或者改造方案：让 chat 上传**也走** `/document/upload_and_parse` 路径（即把附件当作正式文档落 KB），但要承担 KB 污染的代价

---

## 十、初版分析的错误与教训

> 本节用于复盘 + 给后续 reviewer 提供上下文。

### 10.1 初版错误结论

第一轮纸面分析时给出的错误结论：
- ❌ "chat 上传调 `/document/upload_and_parse`"
- ❌ "文件写进 `dia.kb_ids[0]` 绑定的 KB"
- ❌ "上传时同步切块 + 嵌入 + 入索引"
- ❌ "永久污染绑定 KB"

### 10.2 错误根因

**误读 1：API 变量名 vs 实际 URL**

`web/src/utils/api.ts:118`：

```typescript
upload_and_parse: `${api_host}/document/upload_info`
```

JS 变量名取了 `upload_and_parse`，但 URL 是 `/document/upload_info`。仅看 `import api` 处的代码会被变量名误导。

**误读 2：单纯靠 grep 找路由**

第一轮 grep `def upload` 时找到 `document_app.py:1018 upload_and_parse()` 就停了，没追到底确认前端实际调用的是 `:1578 upload_info()`。

**正确做法**：必须从前端 fetch 调用一路追到 URL 字符串字面量，或者直接看 HTTP server access log（这是本次纠错的关键）。

### 10.3 教训

- **不能仅靠静态代码分析下结论**。代码读对了不等于运行时行为对——必须用真实请求 + DB + 物理存储三方对账
- **HTTP 日志是最便宜的真理来源**。`POST /v1/document/upload_info 200` 一行就锁死了路由
- **MinIO `mc ls` 是物理事实**。代码可能错、文档可能旧，但 bucket 里有什么文件不会骗人

---

## 十一、参考文件清单

| 路径 | 作用 |
|---|---|
| `api/apps/document_app.py:1578` | `/document/upload_info` 路由定义 |
| `api/db/services/file_service.py:715` | `FileService.upload_info` 实际逻辑 |
| `api/db/services/file_service.py:660-667` | `get_blob` / `put_blob` MinIO 封装 |
| `api/db/services/file_service.py:774-796` | `FileService.get_files` 提问时拉取 |
| `api/db/services/dialog_service.py:284-305` | `split_file_attachments` 拼 prompt 入口 |
| `api/db/services/dialog_service.py:209-216` | LLM 推理时调用入口 |
| `api/db/services/dialog_service.py:503-511` | Streaming 推理时调用入口 |
| `api/apps/conversation_app.py:201` | `conv.message = deepcopy(...)` 持久化 message |
| `api/apps/conversation_app.py:250` | `ConversationService.update_by_id` 持久化 conversation |
| `web/src/utils/api.ts:118` | 前端实际调用 URL（含命名误导） |
| `web/src/hooks/use-chat-request.ts:401` | 前端 chat 上传 hook |

## 十二、实证命令清单（可复跑）

> 192.168.0.234 部署实例，2026-05-09 验证

### MySQL 校验

```bash
# 1. dialog 绑定的 KB
docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -h 127.0.0.1 rag_flow \
  -e "SELECT id, name, kb_ids FROM dialog WHERE id='9018b0e4397c11f18ffae16917711646'\G"

# 2. conversation 的 message JSON
docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -h 127.0.0.1 \
  --default-character-set=utf8mb4 rag_flow \
  -e "SELECT id, name, dialog_id, LEFT(message, 2500) FROM conversation \
      WHERE id='1986564598984481ae2985a04a2f7359'\G"

# 3. 验证 KB 没有新增文档
docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -h 127.0.0.1 rag_flow \
  -e "SELECT id, name, kb_id, type, create_date FROM document \
      WHERE kb_id='d628f0c2451f11f19a72d7959e6cab27' \
      ORDER BY create_date DESC LIMIT 20;"

# 4. 验证 file 表也没有
docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -h 127.0.0.1 \
  --default-character-set=utf8mb4 rag_flow \
  -e "SELECT id, name, parent_id, type, source_type, size, create_date FROM file \
      WHERE name LIKE '%571%' OR name LIKE '%ANSI%' \
      ORDER BY create_date DESC LIMIT 20;"

# 5. 全库扫"任何与 file/attach 相关的列"
docker exec ragflow-mysql mysql -uroot -pinfini_rag_flow -h 127.0.0.1 rag_flow \
  -e "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS \
      WHERE TABLE_SCHEMA='rag_flow' \
        AND (COLUMN_NAME LIKE '%file%' OR COLUMN_NAME LIKE '%attach%') \
      ORDER BY TABLE_NAME;"
```

### MinIO 校验

```bash
# 1. 列出所有 *-downloads bucket
docker exec ragflow-minio mc alias set local http://localhost:9000 rag_flow infini_rag_flow
docker exec ragflow-minio mc ls local/ | grep -i download

# 2. 列出某用户 bucket 内容
docker exec ragflow-minio mc ls --recursive \
  local/b388be82396511f18ffae16917711646-downloads/
```

### HTTP 日志校验

```bash
# 找 chat 上传请求
docker logs docker-ragflow-qh --since 1h 2>&1 | grep "/upload_info\|/upload_and_parse"
```

---

**评审建议**：reviewer 可重点关注

1. 第六节的孤儿数据问题——需不需要补一个清理脚本作为 v2.5 配套
2. 第七节的"每轮重复 parse 无缓存"——是否值得做 parse 结果缓存（按 `(user_id, blob_id)` 缓存到 Redis）
3. 第九节的 Java 对接策略——是按"不进 KB"维持现状，还是改造成"进 KB"？这是产品决策
4. 第十节的复盘——可作为后续类似分析的检查清单（"先看 access log 再看代码"）
