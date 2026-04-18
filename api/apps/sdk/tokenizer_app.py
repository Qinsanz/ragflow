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
    Analyze queries and generate Elasticsearch query strings
    Request body:
    {
        "queries": ["政府投资项目审计问题", ...],
        "min_match": 0.3 (optional, default 0.3)
    }
    """
    start = time.time()
    req = await get_request_json()
    queries = req.get("queries", [])
    min_match = req.get("min_match", 0.3)

    if not isinstance(queries, list):
        return get_json_result(code=100, message="queries must be a list of strings")

    if not isinstance(min_match, (int, float)) or min_match < 0 or min_match > 1:
        return get_json_result(code=100, message="min_match must be a number between 0 and 1")

    results = []
    for q in queries:
        if not isinstance(q, str):
            results.append({
                "query_string": "",
                "keywords": [],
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
                "fields": match_expr.fields,
                "min_match": match_expr.extra_options.get("minimum_should_match", min_match) if match_expr.extra_options else min_match,
                "original_query": match_expr.extra_options.get("original_query", q) if match_expr.extra_options else q,
            })
        else:
            results.append({
                "query_string": q,
                "keywords": keywords if keywords else [q],
                "fields": queryer.query_fields,
                "min_match": min_match,
                "original_query": q,
            })

    return get_json_result(data={
        "results": results,
        "processing_time": round(time.time() - start, 4)
    })
