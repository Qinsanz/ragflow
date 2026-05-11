# T1 — Python 分词瘦服务

> 预估工时：0.5 天
> 依赖：无（可与 T2/T3 并行）
> 适合工具：Claude Code / 手写

---

## 目标

在 RAGFlow 容器内部署一个 FastAPI 瘦服务，暴露 `/tokenize` 接口。
Java 侧通过 HTTP 调用，获得与入库时完全一致的分词结果。

---

## 为什么不用 Java 分词器

ES 中 `content_ltks` 字段存的是 RAGFlow 的 `rag_tokenizer` 分词后的结果。
如果 Java 侧用 HanLP/jieba 分词，query 分出来的词和文档里存的词不一致，
BM25 命中率会下降 20-30%。用原生 rag_tokenizer 是唯一保证 100% 一致的方式。

---

## 接口定义

### POST /tokenize

**请求**：
```json
{
  "queries": ["政府投资项目审计", "财政预算管理", ...],
  "need_fine_grained": true
}
```

**响应**：
```json
{
  "results": [
    {
      "ltks": "政府 投资 项目 审计",
      "sm_ltks": "政 府 投 资 项 目 审 计",
      "keywords": ["政府", "投资", "项目", "审计"]
    },
    ...
  ],
  "processing_time": 0.003
}
```

### POST /query_analyze

这个接口更重要——它复现 query.py 的 `question()` 方法，
返回构造好的 ES query string 和关键词列表。

**请求**：
```json
{
  "queries": ["政府投资项目审计问题"],
  "min_match": 0.3
}
```

**响应**：
```json
{
  "results": [
    {
      "query_string": "(政府^12.5 投资^8.3 项目^6.1 审计^15.2 ...)",
      "keywords": ["政府", "投资", "项目", "审计", "问题"],
      "fields": [
        "title_tks^10", "title_sm_tks^5", "important_kwd^30",
        "important_tks^20", "question_tks^20", "content_ltks^2", "content_sm_ltks"
      ],
      "min_match": "30%"
    }
  ]
}
```

---

## 实现代码

文件位置：在 RAGFlow 容器内创建 `/ragflow/tokenizer_service.py`

```python
import time
import logging
from fastapi import FastAPI
from pydantic import BaseModel
import uvicorn

# 复用 RAGFlow 原生的分词和查询逻辑
from rag.nlp import rag_tokenizer, query

app = FastAPI(title="RAGFlow Tokenizer Service", version="0.1.0")
queryer = query.FulltextQueryer()

class TokenizeRequest(BaseModel):
    queries: list[str]
    need_fine_grained: bool = True

class QueryAnalyzeRequest(BaseModel):
    queries: list[str]
    min_match: float = 0.3

@app.get("/health")
def health():
    return {"status": "ok"}

@app.post("/tokenize")
def tokenize(req: TokenizeRequest):
    start = time.time()
    results = []
    for q in req.queries:
        ltks = rag_tokenizer.tokenize(q)
        sm_ltks = rag_tokenizer.fine_grained_tokenize(ltks) if req.need_fine_grained else ""
        keywords = [t for t in ltks.split() if t]
        results.append({
            "ltks": ltks,
            "sm_ltks": sm_ltks,
            "keywords": keywords,
        })
    return {"results": results, "processing_time": round(time.time() - start, 4)}

@app.post("/query_analyze")
def query_analyze(req: QueryAnalyzeRequest):
    start = time.time()
    results = []
    for q in req.queries:
        match_expr, keywords = queryer.question(q, min_match=req.min_match)
        if match_expr:
            results.append({
                "query_string": match_expr.query,
                "keywords": keywords,
                "fields": match_expr.fields,
                "min_match": match_expr.extra_options.get("minimum_should_match", req.min_match),
                "original_query": match_expr.extra_options.get("original_query", q),
            })
        else:
            results.append({
                "query_string": q,
                "keywords": keywords if keywords else [q],
                "fields": queryer.query_fields,
                "min_match": req.min_match,
                "original_query": q,
            })
    return {"results": results, "processing_time": round(time.time() - start, 4)}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9385, workers=2)
```

---

## 部署方式

### 方案 A：嵌入 RAGFlow 容器（推荐，最简单）

```bash
# 进入 RAGFlow 容器
docker exec -it docker-ragflow-qh bash

# 安装 FastAPI（RAGFlow 容器通常已有 pip）
pip install fastapi uvicorn

# 创建服务文件（用上面的代码）
cat > /ragflow/tokenizer_service.py << 'EOF'
# ... 上面的代码 ...
EOF

# 后台启动
nohup python /ragflow/tokenizer_service.py > /var/log/tokenizer.log 2>&1 &

# 测试
curl -s -X POST http://localhost:9385/tokenize \
  -H "Content-Type: application/json" \
  -d '{"queries": ["政府投资项目审计"]}' | python3 -m json.tool

curl -s -X POST http://localhost:9385/query_analyze \
  -H "Content-Type: application/json" \
  -d '{"queries": ["政府投资项目审计问题"]}' | python3 -m json.tool
```

### 持久化

如果容器重启要保留：
1. 把 `tokenizer_service.py` 挂载到容器外
2. 修改 RAGFlow 的 docker-compose 加一个 `command` 或 supervisor 配置
3. 或者在 RAGFlow 容器的启动脚本里加一行启动命令

---

## 验收标准

1. `GET /health` 返回 200
2. `POST /tokenize` 能批量处理 10 条 query，耗时 < 10ms
3. `POST /query_analyze` 返回的 query_string 格式与 RAGFlow 的 query.py 一致
4. Java 容器能通过 Docker 网络访问到这个服务
5. 分词结果与 RAGFlow 入库时一致（用同一段文本验证）

---

## Java 侧调用方式（预览，T3 实现）

```java
// TokenizerClient.java
@Component
public class TokenizerClient {
    private final WebClient webClient;

    public TokenizerClient(@Value("${search.tokenizer.url}") String url) {
        this.webClient = WebClient.builder()
            .baseUrl(url)
            .build();
    }

    public List<QueryAnalyzeResult> analyzeQueries(List<String> queries, double minMatch) {
        // POST /query_analyze
        // 返回包含 query_string, keywords, fields, min_match
    }
}
```
