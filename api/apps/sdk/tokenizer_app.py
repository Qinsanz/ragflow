#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import time
from quart import request
from api.utils.api_utils import apikey_required
from api.utils.api_utils import get_json_result, get_request_json, validate_request
from rag.nlp import rag_tokenizer, query

# Initialize FulltextQueryer once at module load time
queryer = query.FulltextQueryer()


@manager.route('/tokenizer/health', methods=['GET'])  # noqa: F821
async def health_check():
    """Health check endpoint"""
    return get_json_result(data={"status": "ok"})


@manager.route('/tokenizer/tokenize', methods=['POST'])  # noqa: F821
@validate_request("queries")
@apikey_required
async def tokenize(tenant_id):
    """
    Tokenize a list of queries
    Request body:
    {
        "queries": ["政府投资项目审计", "财政预算管理", ...],
        "need_fine_grained": true (optional, default true)
    }
    """
    start = time.time()
    req = await get_request_json()
    queries = req.get("queries", [])
    need_fine_grained = req.get("need_fine_grained", True)

    if not isinstance(queries, list):
        return get_json_result(code=100, message="queries must be a list of strings")

    results = []
    for q in queries:
        if not isinstance(q, str):
            results.append({"ltks": "", "sm_ltks": "", "keywords": []})
            continue

        ltks = rag_tokenizer.tokenize(q)
        sm_ltks = rag_tokenizer.fine_grained_tokenize(ltks) if need_fine_grained else ""
        keywords = [t for t in ltks.split() if t]

        results.append({
            "ltks": ltks,
            "sm_ltks": sm_ltks,
            "keywords": keywords,
        })

    return get_json_result(data={
        "results": results,
        "processing_time": round(time.time() - start, 4)
    })


@manager.route('/tokenizer/query_analyze', methods=['POST'])  # noqa: F821
@validate_request("queries")
@apikey_required
async def query_analyze(tenant_id):
    """
    Analyze queries and generate Elasticsearch query strings.

    Request body:
    {
        "queries": ["政府投资项目审计问题", ...],
        "min_match": 0.3 (optional, default 0.3)
    }

    Response (per query):
    {
        "query_string":     <ES query_string DSL 文本>,
        "keywords":         [tok, ...]  flat list（含原 token / 同义词 / 细粒度切词）,
        "keyword_weights":  [[tok, w], ...]  与 rag/nlp/query.py:189 内部
                            `to_dict()` 调用的 `tw.weights(keywords, preprocess=False)`
                            一致；权重已归一（和为 1）。下游做 token-similarity
                            rerank（带 TF-IDF + bigram）需要这份权重。
        "fields":           [field^boost, ...],
        "min_match":        实际生效的 minimum_should_match,
        "original_query":   原始 query 字符串
    }

    `keyword_weights` 为 2026-04-26 新增字段，旧 client 不读不受影响。
    """
    start = time.time()
    req = await get_request_json()
    queries = req.get("queries", [])
    min_match = req.get("min_match", 0.3)

    if not isinstance(queries, list):
        return get_json_result(code=100, message="queries must be a list of strings")

    if not isinstance(min_match, (int, float)) or min_match < 0 or min_match > 1:
        return get_json_result(code=100, message="min_match must be a number between 0 and 1")

    def _kw_weights(kws):
        # 与 rag/nlp/query.py:189 to_dict() 内部一致：preprocess=False。
        # 转 [token, float] 避免 numpy float64 在某些 JSON encoder 上报错。
        if not kws:
            return []
        return [[t, float(w)] for t, w in queryer.tw.weights(kws, preprocess=False)]

    results = []
    for q in queries:
        if not isinstance(q, str):
            results.append({
                "query_string": "",
                "keywords": [],
                "keyword_weights": [],
                "fields": queryer.query_fields,
                "min_match": min_match,
                "original_query": ""
            })
            continue

        match_expr, keywords = queryer.question(q, min_match=min_match)
        if match_expr:
            results.append({
                "query_string": match_expr.matching_text,
                "keywords": keywords,
                "keyword_weights": _kw_weights(keywords),
                "fields": match_expr.fields,
                "min_match": match_expr.extra_options.get("minimum_should_match", min_match) if match_expr.extra_options else min_match,
                "original_query": match_expr.extra_options.get("original_query", q) if match_expr.extra_options else q,
            })
        else:
            # 兜底分支：question() 未生成 MatchTextExpr（极少数纯标点/空白 query）。
            # keywords 缺省退化为 [q]，权重也对该退化值取一遍，保持 keywords 与
            # keyword_weights 同口径，便于 client 直接成对消费。
            final_keywords = keywords if keywords else [q]
            results.append({
                "query_string": q,
                "keywords": final_keywords,
                "keyword_weights": _kw_weights(final_keywords),
                "fields": queryer.query_fields,
                "min_match": min_match,
                "original_query": q,
            })

    return get_json_result(data={
        "results": results,
        "processing_time": round(time.time() - start, 4)
    })
