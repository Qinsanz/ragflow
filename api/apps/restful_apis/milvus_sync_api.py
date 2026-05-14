#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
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
import asyncio
import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional

from quart import request
from common import settings
from common.constants import RetCode
from api.apps import login_required, current_user
from api.utils.api_utils import get_json_result, get_request_json
from rag.nlp import search
from rag.utils.milvus_sync import sync_chunks_to_milvus, list_all_tenant_ids

logger = logging.getLogger(__name__)

# 向量预览长度：返回前 N 维用于肉眼比对，完整向量可通过 include_full_vector=true 获取
_VEC_PREVIEW = 8


def _to_native(v):
    """Recursively coerce protobuf containers (e.g. google._upb._message.RepeatedScalarContainer)
    and other non-JSON-friendly types into native Python primitives.

    Why: pymilvus returns row values backed by protobuf objects. They pass `isinstance(list)` checks
    in some cases but Pydantic/jsonify cannot serialize them, raising
    `PydanticSerializationError(Unable to serialize unknown type: RepeatedScalarContainer)`.
    """
    if v is None or isinstance(v, (str, bytes, bool, int, float)):
        return v
    if isinstance(v, dict):
        return {str(k): _to_native(x) for k, x in v.items()}
    # numpy scalar (np.float32 / np.int64 etc.): not a `float` subclass on every
    # numpy version, so isinstance() above can miss them. .item() returns a native primitive.
    if hasattr(v, "item") and not hasattr(v, "__len__"):
        try:
            return v.item()
        except Exception:
            pass
    try:
        return [_to_native(x) for x in v]
    except TypeError:
        return v


@manager.route("/milvus/sync", methods=["POST"])  # noqa: F821
@login_required
async def milvus_sync():
    """
    触发 ES 存量数据同步到 Milvus。

    Request body (均可选):
    {
        "tenant_id": "xxx",       // 不传则同步当前登录用户的 tenant
        "all_tenants": true,      // true 则全量同步所有 tenant（需管理员）
        "kb_ids": ["id1", "id2"], // 可选，限定知识库
        "doc_ids": ["id1"],       // 可选，限定文档
        "batch_size": 100,        // 默认 100
        "delay": 0.1              // 默认 0.1s
    }

    Response:
    {
        "code": 0,
        "data": {
            "tenants": [...],
            "total": 12307,
            "success": 11891,
            "skipped": 416,
            "skipped_breakdown": {"kg": 411, "empty": 5, "other": 0},
            "failed": 0,
            "duration": 12.5
        }
    }

    说明：
    - success: 成功写入 Milvus
    - skipped: 按设计不需要向量，非错误。
        - kg: knowledge_graph_kwd 非空，是 GraphRAG 子图元数据
        - empty: chunk 内容为空（例如 xlsx 空表头）
        - other: 其他无向量异常，少见，用于排查
    - failed: Milvus 写入真失败（异常 / 返回 False）
    """
    req = (await get_request_json()) or {}

    all_tenants = req.get("all_tenants", False)
    kb_ids = req.get("kb_ids") or None
    doc_ids = req.get("doc_ids") or None
    batch_size = int(req.get("batch_size", 100))
    delay = float(req.get("delay", 0.1))
    explicit_tenant_id = req.get("tenant_id")

    # tenant_ids: 本次需要同步的所有 tenant
    # tenant_kb_filter: 当不同 tenant 拥有的 kb_ids 不同时，按 tenant 拆分 kb 列表；
    #                   None 表示所有 tenant 都共用同一份 kb_ids（来自请求体）
    tenant_kb_filter = None

    if all_tenants:
        if not getattr(current_user, "is_superuser", False):
            return get_json_result(
                code=RetCode.PERMISSION_ERROR,
                message="all_tenants mode requires superuser privileges"
            )
        tenant_ids = list_all_tenant_ids()
        if not tenant_ids:
            return get_json_result(
                code=RetCode.NOT_FOUND,
                message="No ragflow_* indices found in Elasticsearch"
            )
        logger.info(f"[milvus_sync] all_tenants mode, found {len(tenant_ids)} tenant(s): {tenant_ids}")
    elif kb_ids and not explicit_tenant_id:
        # 只传 kb_ids、没传 tenant_id → 反查每个 KB 的 tenant，按 tenant 分组刷新
        from api.db.services.knowledgebase_service import KnowledgebaseService
        kbs = list(KnowledgebaseService.get_by_ids(kb_ids))
        found = {kb.id: kb.tenant_id for kb in kbs}
        missing = [k for k in kb_ids if k not in found]
        if missing:
            return get_json_result(
                code=RetCode.NOT_FOUND,
                message=f"unknown kb_ids: {missing}"
            )
        tenant_kb_filter = {}
        for kid, tid in found.items():
            tenant_kb_filter.setdefault(tid, []).append(kid)
        tenant_ids = list(tenant_kb_filter.keys())
        logger.info(f"[milvus_sync] kb-driven mode: resolved {len(kb_ids)} kb_ids to "
                    f"{len(tenant_ids)} tenant(s): {tenant_kb_filter}")
    else:
        tid = explicit_tenant_id or current_user.id
        tenant_ids = [tid]
        logger.info(f"[milvus_sync] single tenant mode: {tid}")

    t0 = time.time()
    total_all = success_all = failed_all = 0
    skipped_all = skipped_kg_all = skipped_empty_all = skipped_other_all = 0
    dropped_legacy_all = []
    created_indexes_all: dict = {}
    tenant_results = []

    for tid in tenant_ids:
        effective_kb_ids = tenant_kb_filter[tid] if tenant_kb_filter else kb_ids
        logger.info(f"[milvus_sync] syncing tenant={tid}, kb_ids={effective_kb_ids}, doc_ids={doc_ids}, "
                    f"batch_size={batch_size}, delay={delay}")
        result = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda _tid=tid, _kbs=effective_kb_ids: sync_chunks_to_milvus(
                tenant_id=_tid,
                kb_ids=_kbs,
                doc_ids=doc_ids,
                batch_size=batch_size,
                delay=delay,
            )
        )
        total_all += result["total"]
        success_all += result["success"]
        failed_all += result["failed"]
        skipped_all += result.get("skipped", 0)
        br = result.get("skipped_breakdown") or {}
        skipped_kg_all += br.get("kg", 0)
        skipped_empty_all += br.get("empty", 0)
        skipped_other_all += br.get("other", 0)
        dropped_legacy_all.extend(result.get("dropped_legacy_collections") or [])
        for col, fields in (result.get("created_scalar_indexes") or {}).items():
            created_indexes_all[col] = fields
        tenant_results.append({
            "tenant_id": tid,
            **result,
        })
        logger.info(f"[milvus_sync] tenant={tid} done: {result}")

    overall_duration = round(time.time() - t0, 2)
    logger.info(f"[milvus_sync] overall done: total={total_all}, success={success_all}, "
                f"skipped={skipped_all} (kg={skipped_kg_all}, empty={skipped_empty_all}, "
                f"other={skipped_other_all}), failed={failed_all}, duration={overall_duration}s")

    data = {
        "tenants": tenant_results,
        "total": total_all,
        "success": success_all,
        "skipped": skipped_all,
        "skipped_breakdown": {
            "kg": skipped_kg_all,
            "empty": skipped_empty_all,
            "other": skipped_other_all,
        },
        "failed": failed_all,
        "duration": overall_duration,
        "dropped_legacy_collections": dropped_legacy_all,
        "created_scalar_indexes": created_indexes_all,
    }

    if failed_all > 0:
        return get_json_result(code=RetCode.SERVER_ERROR, message=f"{failed_all} chunks failed", data=data)

    return get_json_result(data=data)


# ────────────────────────────────────────────────────────────────
# Milvus 与 ES 一致性核对工具
# ────────────────────────────────────────────────────────────────

def _vec_stats(vec):
    """Return (preview, dim, l2_norm, non_zero_cnt) for a vector list."""
    if not isinstance(vec, list) or not vec:
        return None, 0, 0.0, 0
    try:
        dim = len(vec)
        norm = math.sqrt(sum(float(x) * float(x) for x in vec))
        non_zero = sum(1 for x in vec if float(x) != 0.0)
        preview = [round(float(x), 6) for x in vec[:_VEC_PREVIEW]]
        return preview, dim, round(norm, 6), non_zero
    except Exception:
        return None, 0, 0.0, 0


def _verify_mysql(doc_id: str) -> dict:
    """Pull doc-level tags / ext_json from MySQL Document row for cross-checking
    against ES chunks and Milvus chunks. Free-form ext_json is returned verbatim
    as a string (no parsing — user may store anything).
    """
    out = {
        "doc_id": doc_id,
        "found": False,
        "kb_id": None,
        "tenant_id": None,
        "name": None,
        "tags": [],
        "customer_tags": [],
        "ext_json": "",
        "error": None,
    }
    try:
        from api.db.db_models import Document, Knowledgebase
        doc_info = (
            Document.select(Document, Knowledgebase.tenant_id)
            .join(Knowledgebase, on=(Knowledgebase.id == Document.kb_id))
            .where(Document.id == doc_id)
            .first()
        )
        if not doc_info:
            return out
        out["found"] = True
        out["kb_id"] = doc_info.kb_id
        out["tenant_id"] = doc_info.knowledgebase.tenant_id
        out["name"] = doc_info.name
        out["tags"] = list(doc_info.tags or [])
        out["customer_tags"] = list(getattr(doc_info, "customer_tags", None) or [])
        # ext_json 可能是 None / 空串 / 任意自由文本，直接当字符串透传
        ev = getattr(doc_info, "ext_json", "") or ""
        if not isinstance(ev, str):
            ev = str(ev)
        out["ext_json"] = ev
    except Exception as e:
        logger.error(f"[milvus_verify] MySQL query failed: {e}", exc_info=True)
        out["error"] = f"MySQL query failed: {e}"
    return out


def _verify_es(tenant_id: str, doc_id: str, include_full_vector: bool) -> dict:
    """Fetch all ES chunks for doc_id and summarize vector info + tag_kwd / ext_tks."""
    out = {
        "index": None,
        "index_exists": False,
        "total": 0,
        "with_vec": 0,
        "no_vec": 0,
        "no_vec_breakdown": {"kg": 0, "empty": 0, "other": 0},
        "vec_fields": [],
        "vec_dims": {},
        "ids": [],
        # tag_kwd / ext_tks 聚合：用 set 收集后转 sorted list；ext_tks 通常文档级一致，
        # 出现 distinct>1 直接说明 chunk 之间不一致，往往是同步漏写或 ES update_by_query 半成功。
        "tag_kwd_set": [],
        "customer_tag_kwd_set": [],
        "ext_tks_distinct": [],
        "ext_tks_distinct_count": 0,
        "sample": None,
        "error": None,
    }
    if not hasattr(settings.docStoreConn, "es"):
        out["error"] = f"docStoreConn type={type(settings.docStoreConn).__name__} not supported (elasticsearch only)"
        return out

    es_index = search.index_name(tenant_id)
    out["index"] = es_index
    try:
        if not settings.docStoreConn.index_exist(es_index, ""):
            return out
        out["index_exists"] = True

        es_query = {
            "query": {"bool": {"filter": [{"term": {"doc_id": doc_id}}]}},
            "_source": ["kb_id", "doc_id", "tag_kwd", "customer_tag_kwd", "ext_tks", "knowledge_graph_kwd",
                        "content_with_weight", "q_*_vec"],
            "size": 10000,
        }
        resp = settings.docStoreConn.es.search(
            index=es_index, body=es_query, request_timeout=60
        )
        hits = resp["hits"]["hits"]
        total_hits = resp["hits"]["total"]["value"] if isinstance(resp["hits"]["total"], dict) else resp["hits"]["total"]
        out["total"] = total_hits

        vec_field_set = set()
        vec_dim_counter = {}
        tag_kwd_set: set = set()
        customer_tag_kwd_set: set = set()
        ext_tks_set: set = set()
        for hit in hits:
            src = hit["_source"]
            out["ids"].append(hit["_id"])
            vfs = [k for k in src if k.startswith("q_") and k.endswith("_vec")]
            has_vec = False
            for vf in vfs:
                val = src.get(vf)
                if isinstance(val, list) and val:
                    vec_field_set.add(vf)
                    vec_dim_counter[vf] = vec_dim_counter.get(vf, 0) + 1
                    has_vec = True
            if has_vec:
                out["with_vec"] += 1
            else:
                out["no_vec"] += 1
                if src.get("knowledge_graph_kwd"):
                    out["no_vec_breakdown"]["kg"] += 1
                elif not (src.get("content_with_weight") or ""):
                    out["no_vec_breakdown"]["empty"] += 1
                else:
                    out["no_vec_breakdown"]["other"] += 1

            # tag_kwd 是 list[str]；展平到全局 set 看本 doc 用过哪些标签
            tk = src.get("tag_kwd") or []
            if isinstance(tk, list):
                for t in tk:
                    if isinstance(t, str):
                        tag_kwd_set.add(t)
            elif isinstance(tk, str) and tk:
                tag_kwd_set.add(tk)

            # customer_tag_kwd 同 tag_kwd（与 tags 平行的客户标签）
            ctk = src.get("customer_tag_kwd") or []
            if isinstance(ctk, list):
                for t in ctk:
                    if isinstance(t, str):
                        customer_tag_kwd_set.add(t)
            elif isinstance(ctk, str) and ctk:
                customer_tag_kwd_set.add(ctk)

            # ext_tks 是单个文本字段；正常情况下同一 doc 所有 chunk 应当一致
            ev = src.get("ext_tks")
            if isinstance(ev, list):
                ev = " ".join(str(x) for x in ev)
            elif ev is None:
                ev = ""
            elif not isinstance(ev, str):
                ev = str(ev)
            ext_tks_set.add(ev)

        out["vec_fields"] = sorted(vec_field_set)
        out["vec_dims"] = vec_dim_counter
        out["tag_kwd_set"] = sorted(tag_kwd_set)
        out["customer_tag_kwd_set"] = sorted(customer_tag_kwd_set)
        out["ext_tks_distinct"] = sorted(ext_tks_set)
        out["ext_tks_distinct_count"] = len(ext_tks_set)

        if hits:
            s = hits[0]["_source"]
            vf = next((k for k in s if k.startswith("q_") and k.endswith("_vec") and isinstance(s[k], list) and s[k]), None)
            preview, dim, norm, nz = _vec_stats(s.get(vf) if vf else None)
            sample = {
                "id": hits[0]["_id"],
                "kb_id": s.get("kb_id", ""),
                "doc_id": s.get("doc_id", ""),
                "tag_kwd": s.get("tag_kwd") or [],
                "customer_tag_kwd": s.get("customer_tag_kwd") or [],
                "ext_tks": s.get("ext_tks") or "",
                "knowledge_graph_kwd": s.get("knowledge_graph_kwd", ""),
                "content_preview": (s.get("content_with_weight") or "")[:200],
                "vec_field": vf,
                "vec_dim": dim,
                "vec_norm": norm,
                "vec_non_zero": nz,
                "vec_preview": preview,
            }
            if include_full_vector and vf:
                sample["vec_full"] = list(s.get(vf, []))
            out["sample"] = sample

    except Exception as e:
        logger.error(f"[milvus_verify] ES query failed: {e}", exc_info=True)
        out["error"] = f"ES query failed: {e}"
    return out


def _verify_milvus(tenant_id: str, doc_id: str, include_full_vector: bool) -> dict:
    """Query Milvus for all collections of the tenant that contain doc_id.

    Also pulls tag_kwd and (when collection schema has it) ext_json so callers
    can eyeball the same fields across MySQL / ES / Milvus without re-querying.
    ext_json is treated as opaque free-form text — no parsing, just string compare.
    """
    out = {
        "enabled": False,
        "expected_collection_hint": None,
        "collections_found": [],
        "per_collection": {},
        "total": 0,
        "ids": [],
        # 同 ES 的全局聚合：tag_kwd / customer_tag_kwd 展平 set；ext_json 收 distinct（distinct>1 直接说明不一致）
        "tag_kwd_set": [],
        "customer_tag_kwd_set": [],
        "customer_tag_kwd_field_present": False,  # 老 collection 没这个字段时给前端显式标识
        "ext_json_distinct": [],
        "ext_json_distinct_count": 0,
        "ext_json_field_present": False,
        "sample": None,
        "error": None,
    }
    if not settings.milvusConn or not settings.milvusConn.enabled:
        out["error"] = "milvusConn not enabled"
        return out
    out["enabled"] = True

    try:
        from pymilvus import Collection
    except Exception as e:
        out["error"] = f"pymilvus import failed: {e}"
        return out

    alias = settings.milvusConn.alias
    collections = settings.milvusConn._list_tenant_collections(tenant_id)
    out["collections_found"] = collections
    if collections:
        out["expected_collection_hint"] = collections[0]

    esc = doc_id.replace('"', '\\"')
    expr = f'doc_id == "{esc}"'

    tag_kwd_set: set = set()
    customer_tag_kwd_set: set = set()
    ext_json_set: set = set()
    any_collection_has_ext = False
    any_collection_has_customer_tag = False

    first_sample_set = False
    for cname in collections:
        try:
            col = Collection(cname, using=alias)
            col.load()
            schema_fields = {f.name for f in col.schema.fields}
            has_ext = "ext_json" in schema_fields
            has_customer_tag = "customer_tag_kwd" in schema_fields
            if has_ext:
                any_collection_has_ext = True
            if has_customer_tag:
                any_collection_has_customer_tag = True
            output_fields = ["chunk_id", "kb_id", "doc_id", "tag_kwd", "vector"]
            if has_customer_tag:
                output_fields.insert(4, "customer_tag_kwd")
            if has_ext:
                output_fields.insert(-1, "ext_json")
            rows = col.query(
                expr=expr,
                output_fields=output_fields,
                limit=16384,
            )
            # Convert Milvus rows (and their protobuf values) into native Python primitives
            rows = [_to_native(r.to_dict() if hasattr(r, "to_dict") else r) for r in rows]
        except Exception as e:
            logger.error(f"[milvus_verify] query collection {cname} failed: {e}", exc_info=True)
            out["per_collection"][cname] = {"count": 0, "error": str(e)}
            continue

        ids = [r.get("chunk_id") for r in rows]
        out["ids"].extend(ids)
        out["total"] += len(rows)
        out["per_collection"][cname] = {
            "count": len(rows),
            "ids_sample": ids[:10],
            "has_ext_json_field": has_ext,
            "has_customer_tag_kwd_field": has_customer_tag,
        }

        # 聚合 tag_kwd / customer_tag_kwd / ext_json
        for r in rows:
            tk = r.get("tag_kwd") or []
            if isinstance(tk, list):
                for t in tk:
                    if isinstance(t, str):
                        tag_kwd_set.add(t)
            elif isinstance(tk, str) and tk:
                tag_kwd_set.add(tk)
            if has_customer_tag:
                ctk = r.get("customer_tag_kwd") or []
                if isinstance(ctk, list):
                    for t in ctk:
                        if isinstance(t, str):
                            customer_tag_kwd_set.add(t)
                elif isinstance(ctk, str) and ctk:
                    customer_tag_kwd_set.add(ctk)
            if has_ext:
                ev = r.get("ext_json", "")
                if ev is None:
                    ev = ""
                elif not isinstance(ev, str):
                    ev = str(ev)
                ext_json_set.add(ev)

        if rows and not first_sample_set:
            r0 = rows[0]
            vec = r0.get("vector") or []
            preview, dim, norm, nz = _vec_stats(vec)
            sample = {
                "collection": cname,
                "chunk_id": r0.get("chunk_id"),
                "kb_id": r0.get("kb_id"),
                "doc_id": r0.get("doc_id"),
                "tag_kwd": r0.get("tag_kwd"),
                "customer_tag_kwd": r0.get("customer_tag_kwd") if has_customer_tag else None,
                "has_customer_tag_kwd_field": has_customer_tag,
                "ext_json": r0.get("ext_json", "") if has_ext else None,
                "has_ext_json_field": has_ext,
                "vec_dim": dim,
                "vec_norm": norm,
                "vec_non_zero": nz,
                "vec_preview": preview,
            }
            if include_full_vector:
                sample["vec_full"] = vec
            out["sample"] = sample
            first_sample_set = True

    out["tag_kwd_set"] = sorted(tag_kwd_set)
    out["customer_tag_kwd_set"] = sorted(customer_tag_kwd_set)
    out["customer_tag_kwd_field_present"] = any_collection_has_customer_tag
    out["ext_json_distinct"] = sorted(ext_json_set)
    out["ext_json_distinct_count"] = len(ext_json_set)
    out["ext_json_field_present"] = any_collection_has_ext

    return out


def _compare_same_id_vector(es_info: dict, milvus_info: dict, tenant_id: str, include_full_vector: bool) -> dict:
    """If there's at least one id present in both, pull the vector from both
    sides and compare preview + norm. Surfaces silent double-write mismatches."""
    cmp = {"same_id_checked": None, "es_vec_preview": None,
           "milvus_vec_preview": None, "preview_equal": None,
           "norm_diff": None, "note": None}
    if not es_info.get("ids") or not milvus_info.get("ids"):
        cmp["note"] = "one side empty, skip"
        return cmp
    common = set(es_info["ids"]) & set(milvus_info["ids"])
    if not common:
        cmp["note"] = "no common id, skip"
        return cmp
    pick = next(iter(common))
    cmp["same_id_checked"] = pick

    try:
        es_index = search.index_name(tenant_id)
        r = settings.docStoreConn.es.get(index=es_index, id=pick, _source=["q_*_vec"])
        src = r.get("_source", {})
        vf = next((k for k in src if k.startswith("q_") and k.endswith("_vec") and isinstance(src[k], list)), None)
        es_vec = list(src.get(vf, [])) if vf else None
        es_prev, _, es_norm, _ = _vec_stats(es_vec)
        cmp["es_vec_preview"] = es_prev
    except Exception as e:
        cmp["note"] = f"ES fetch failed: {e}"
        return cmp

    try:
        from pymilvus import Collection
        alias = settings.milvusConn.alias
        for cname in settings.milvusConn._list_tenant_collections(tenant_id):
            col = Collection(cname, using=alias); col.load()
            esc = pick.replace('"', '\\"')
            rows = col.query(expr=f'chunk_id == "{esc}"',
                             output_fields=["chunk_id", "vector"], limit=2)
            # Convert Milvus rows (and their protobuf values) into native Python primitives
            rows = [_to_native(r.to_dict() if hasattr(r, "to_dict") else r) for r in rows]
            if rows:
                mv = rows[0].get("vector") or []
                mv_prev, _, mv_norm, _ = _vec_stats(mv)
                cmp["milvus_vec_preview"] = mv_prev
                cmp["preview_equal"] = (es_prev == mv_prev)
                cmp["norm_diff"] = round(abs(es_norm - mv_norm), 6)
                break
    except Exception as e:
        cmp["note"] = f"Milvus fetch failed: {e}"
    return cmp


@manager.route("/milvus/verify", methods=["GET"])  # noqa: F821
@login_required
async def milvus_verify():
    """
    对比 MySQL / ES / Milvus 中同一 doc_id 的数据，排查双写问题。

    Query params:
        doc_id (required): 要核对的文档 ID
        tenant_id (optional): 不传时自动取 doc 所属 KB 的 owner tenant（chunk 索引按 KB
            owner 命名）。仅在跨租户排错或 doc 元数据丢失时才需要显式覆盖。
        include_full_vector (optional, default false): 是否返回完整向量（1024 维数据量较大）

    Response data 关键字段:
    {
      "tenant_id": "...",
      "doc_id": "...",
      "mysql": {
        "found": true, "kb_id": "...", "name": "...",
        "tags": ["t1","t2"], "ext_json": "<free-form 字符串>"
      },
      "es": {
        "index": "ragflow_<tenant>", "total": 42, "with_vec": 40, "no_vec": 2,
        "tag_kwd_set": ["t1","t2"],            // 本 doc 在 chunk 索引里出现过的 tag 全集
        "ext_tks_distinct": ["..."],           // 本 doc 在 chunk 索引里出现过的 ext_tks 去重值
        "ext_tks_distinct_count": 1,           // > 1 表明同 doc 不同 chunk 之间不一致
        "sample": {id, tag_kwd, ext_tks, content_preview, vec_dim, vec_preview}
      },
      "milvus": {
        "enabled": true, "collections_found": [...], "total": 40,
        "ext_json_field_present": true,        // 老 collection 没扩字段时为 false
        "tag_kwd_set": ["t1","t2"],
        "ext_json_distinct": ["..."],
        "ext_json_distinct_count": 1,
        "sample": {chunk_id, tag_kwd, ext_json, vec_dim, vec_preview}
      },
      "diff": {
        "status": "OK" | "EMPTY" | "ES_ONLY" | "MILVUS_ONLY"
                  | "MISSING_IN_MILVUS" | "ORPHAN_IN_MILVUS" | "MIXED",
        "es_total", "milvus_total", "matched", ...,
        "vector_sample": { ... },
        "tags": {
          "mysql": [...], "es": [...], "milvus": [...],
          "mysql_es_match", "mysql_milvus_match", "es_milvus_match", "all_match",
          "missing_in_es", "missing_in_milvus", "es_only", "milvus_only"
        },
        "ext": {
          "mysql": "<str>", "es": "<str>", "milvus": "<str>",
          "es_distinct_values": [...], "es_consistent_across_chunks": true,
          "milvus_distinct_values": [...], "milvus_consistent_across_chunks": true,
          "milvus_field_present": true,
          "mysql_es_match", "mysql_milvus_match", "es_milvus_match", "all_match"
            // *_match 为 null 表示该层缺数据/缺字段，无法对比（例如老 Milvus 无 ext_json）
        }
      }
    }

    注意：ext_json 是用户自由文本/JSON 字符串，全程按字符串原样对比，不做 JSON parse。
    """
    doc_id = (request.args.get("doc_id") or "").strip()
    if not doc_id:
        return get_json_result(code=RetCode.ARGUMENT_ERROR, message="doc_id is required")

    # 显式 tenant_id 优先；否则从 doc → KB → tenant 推（在 _do 里 mysql 查到后再赋值）。
    # 不能默认 fallback 到 current_user.id —— 团队 / 共享 KB 场景下调用者 tenant 与
    # KB owner tenant 经常不一致，按 caller tenant 查只会查到空索引误导排查
    # （历史上踩过坑：doc_id 复制带空格 → mysql 找不到 → 默默退回 current_user 的索引
    # → 输出像是数据漂移，其实是查错对象）。
    explicit_tenant = (request.args.get("tenant_id") or "").strip()
    include_full_vector = (request.args.get("include_full_vector") or "false").lower() == "true"

    def _do():
        mysql_info = _verify_mysql(doc_id)
        # 没显式传 tenant_id 时，必须从 mysql 推。如果 doc 在 mysql 里都不存在，
        # 没法判断该查哪个租户的索引 → 直接返回 NOT_FOUND，避免静默查错对象误导用户。
        # 显式传了 tenant_id 的场景仍允许查（用于 doc 已被 MySQL 删除但 ES/Milvus
        # 还有残留 chunk 的脏数据排查）。
        if not mysql_info.get("found") and not explicit_tenant:
            return {
                "_error": {
                    "code": RetCode.NOT_FOUND,
                    "message": (
                        f"doc_id '{doc_id}' not found in MySQL. "
                        f"Check doc_id is correct and not URL-encoded with extra spaces. "
                        f"To force a cross-store check (e.g. doc deleted from MySQL but "
                        f"ES/Milvus has残留 chunk), pass explicit ?tenant_id=<tenant>."
                    ),
                },
                "mysql": mysql_info,
            }
        # KB owner tenant 是 chunk 索引/collection 命名依据 (search.index_name)。
        # bulk_update_tags / update_tags 也是按这个 tenant 写的，verify 必须对齐。
        kb_owner_tenant = mysql_info.get("tenant_id") or ""
        # 显式 tenant > KB owner > current_user（仅显式传 tenant 时这条 fallback 有意义）
        effective_tenant = explicit_tenant or kb_owner_tenant or current_user.id
        es_info = _verify_es(effective_tenant, doc_id, include_full_vector)
        milvus_info = _verify_milvus(effective_tenant, doc_id, include_full_vector)

        es_ids = set(es_info.get("ids") or [])
        mv_ids = set(milvus_info.get("ids") or [])
        # 扣掉 ES 里设计上本就无向量的 chunk（KG 子图 / 空内容），对比才公平
        no_vec = es_info.get("no_vec", 0)
        es_expected_in_milvus = max(len(es_ids) - no_vec, 0)

        matched = len(es_ids & mv_ids)
        es_only = es_ids - mv_ids
        mv_only = mv_ids - es_ids

        if len(es_ids) == 0 and len(mv_ids) == 0:
            status = "EMPTY"
        elif len(mv_ids) == 0:
            status = "ES_ONLY"
        elif len(es_ids) == 0:
            status = "MILVUS_ONLY"
        elif len(mv_ids) == es_expected_in_milvus and matched == es_expected_in_milvus:
            status = "OK"
        elif es_only and not mv_only:
            status = "MISSING_IN_MILVUS"
        elif mv_only and not es_only:
            status = "ORPHAN_IN_MILVUS"
        else:
            status = "MIXED"

        # ── tags 三方一致性 ────────────────────────────────────────
        # MySQL.tags(list) vs ES 里 tag_kwd 全集 vs Milvus 里 tag_kwd 全集
        mysql_tags_set = set(mysql_info.get("tags") or [])
        es_tag_set = set(es_info.get("tag_kwd_set") or [])
        mv_tag_set = set(milvus_info.get("tag_kwd_set") or [])
        tags_diff = {
            "mysql": sorted(mysql_tags_set),
            "es":    sorted(es_tag_set),
            "milvus": sorted(mv_tag_set),
            "mysql_es_match":     mysql_tags_set == es_tag_set,
            "mysql_milvus_match": mysql_tags_set == mv_tag_set,
            "es_milvus_match":    es_tag_set == mv_tag_set,
            "all_match": mysql_tags_set == es_tag_set == mv_tag_set,
            "es_only": sorted(es_tag_set - mysql_tags_set),
            "milvus_only": sorted(mv_tag_set - mysql_tags_set),
            "missing_in_es":     sorted(mysql_tags_set - es_tag_set),
            "missing_in_milvus": sorted(mysql_tags_set - mv_tag_set),
        }

        # ── customer_tags 三方一致性 ───────────────────────────────
        # MySQL.customer_tags(list) vs ES customer_tag_kwd 全集 vs Milvus customer_tag_kwd 全集
        # Milvus 老 collection 没该字段时 *_match 设为 None（不参与对比）
        mysql_ctags_set = set(mysql_info.get("customer_tags") or [])
        es_ctag_set = set(es_info.get("customer_tag_kwd_set") or [])
        mv_ctag_set = set(milvus_info.get("customer_tag_kwd_set") or [])
        mv_has_ctag_field = milvus_info.get("customer_tag_kwd_field_present", False)
        customer_tags_diff = {
            "mysql": sorted(mysql_ctags_set),
            "es":    sorted(es_ctag_set),
            "milvus": sorted(mv_ctag_set),
            "milvus_field_present": mv_has_ctag_field,
            "mysql_es_match":     mysql_ctags_set == es_ctag_set,
            "mysql_milvus_match": (mysql_ctags_set == mv_ctag_set) if mv_has_ctag_field else None,
            "es_milvus_match":    (es_ctag_set == mv_ctag_set) if mv_has_ctag_field else None,
            "all_match": (
                mysql_ctags_set == es_ctag_set == mv_ctag_set
                if mv_has_ctag_field else (mysql_ctags_set == es_ctag_set)
            ),
            "es_only": sorted(es_ctag_set - mysql_ctags_set),
            "milvus_only": sorted(mv_ctag_set - mysql_ctags_set),
            "missing_in_es":     sorted(mysql_ctags_set - es_ctag_set),
            "missing_in_milvus": sorted(mysql_ctags_set - mv_ctag_set),
        }

        # ── ext 三方一致性 ────────────────────────────────────────
        # MySQL.ext_json (单个字符串) vs ES 全部 chunk 的 ext_tks (期望同一文档所有 chunk 都一致)
        # vs Milvus 全部 chunk 的 ext_json (同上)。free-form 文本，纯字符串比对。
        mysql_ext = mysql_info.get("ext_json", "") or ""
        es_ext_distinct = es_info.get("ext_tks_distinct") or []
        mv_ext_distinct = milvus_info.get("ext_json_distinct") or []
        es_ext_consistent = len(es_ext_distinct) <= 1
        mv_ext_consistent = len(mv_ext_distinct) <= 1
        es_ext_value     = es_ext_distinct[0] if es_ext_distinct else ""
        mv_ext_value     = mv_ext_distinct[0] if mv_ext_distinct else ""
        ext_diff = {
            "mysql": mysql_ext,
            "es": es_ext_value,
            "es_distinct_values": es_ext_distinct,
            "es_consistent_across_chunks": es_ext_consistent,
            "milvus": mv_ext_value,
            "milvus_distinct_values": mv_ext_distinct,
            "milvus_consistent_across_chunks": mv_ext_consistent,
            "milvus_field_present": milvus_info.get("ext_json_field_present", False),
            "mysql_es_match":     mysql_ext == es_ext_value if es_ext_consistent else False,
            "mysql_milvus_match": (
                mysql_ext == mv_ext_value
                if (mv_ext_consistent and milvus_info.get("ext_json_field_present"))
                else None  # 老 collection 没字段 → 不参与对比
            ),
            "es_milvus_match": (
                es_ext_value == mv_ext_value
                if (es_ext_consistent and mv_ext_consistent and milvus_info.get("ext_json_field_present"))
                else None
            ),
            "all_match": (
                es_ext_consistent and mv_ext_consistent
                and mysql_ext == es_ext_value == mv_ext_value
                if milvus_info.get("ext_json_field_present")
                else (es_ext_consistent and mysql_ext == es_ext_value)
            ),
        }

        diff = {
            "status": status,
            "es_total": len(es_ids),
            "es_expected_in_milvus": es_expected_in_milvus,
            "milvus_total": len(mv_ids),
            "matched": matched,
            "es_only_count": len(es_only),
            "milvus_only_count": len(mv_only),
            "es_only_ids_sample": list(es_only)[:10],
            "milvus_only_ids_sample": list(mv_only)[:10],
            "vector_sample": _compare_same_id_vector(es_info, milvus_info, effective_tenant, include_full_vector),
            "tags": tags_diff,
            "customer_tags": customer_tags_diff,
            "ext": ext_diff,
        }

        # trim large arrays before returning, 保留前 50 个 id 便于排查即可
        es_info["ids"] = es_info["ids"][:50]
        milvus_info["ids"] = milvus_info["ids"][:50]

        return {
            # 实际用于查 ES/Milvus 的 tenant；调用者排错时一眼看出查的是哪个索引
            "tenant_id": effective_tenant,
            "tenant_id_source": (
                "explicit" if explicit_tenant
                else ("kb_owner" if kb_owner_tenant else "fallback_current_user")
            ),
            "doc_id": doc_id,
            "mysql": mysql_info,
            "es": es_info,
            "milvus": milvus_info,
            "diff": diff,
        }

    data = await asyncio.get_event_loop().run_in_executor(None, _do)
    # _do 在 doc 不存在且未显式传 tenant 时会塞一个 _error 字典，这里翻译成 HTTP 错误。
    # 把 mysql 查询结果也带回去，便于调用方一眼看到 found=false 是预期还是数据问题。
    err = data.get("_error") if isinstance(data, dict) else None
    if err:
        logger.info(f"[milvus_verify] doc_id={doc_id}: {err.get('message')}")
        return get_json_result(code=err["code"], message=err["message"], data={"mysql": data.get("mysql")})
    diff = data["diff"]
    effective_tenant = data["tenant_id"]
    logger.info(
        f"[milvus_verify] tenant={effective_tenant} ({data['tenant_id_source']}), doc_id={doc_id}, "
        f"status={diff['status']}, es={diff['es_total']}, milvus={diff['milvus_total']}, matched={diff['matched']}, "
        f"tags_all_match={diff['tags']['all_match']}, "
        f"customer_tags_all_match={diff['customer_tags']['all_match']}, "
        f"customer_tag_field_in_milvus={diff['customer_tags']['milvus_field_present']}, "
        f"ext_all_match={diff['ext']['all_match']}, "
        f"ext_field_in_milvus={diff['ext']['milvus_field_present']}"
    )
    return get_json_result(data=data)


# ────────────────────────────────────────────────────────────────
# 三层数据 reconcile：MySQL → ES → Milvus
# ────────────────────────────────────────────────────────────────
#
# 设计目标：把 MySQL `documents` 表里的 doc-level 字段（用户人工编辑产物，
# 例如 tags / customer_tags / ext_json）按 doc 推到 ES chunk 索引；可选地
# drop & 全量重建 Milvus collection（仅 Milvus 2.4.x 不支持在线扩字段时用）。
#
# 字段不可知（field-agnostic）：未来加新字段只在 DOC_LEVEL_SYNC_FIELDS 注册表
# 加一项即可，端点不用改、脚本不用写。

def _norm_list_str(raw: Any) -> List[str]:
    """tags / customer_tags 这类 list[str] 字段从 MySQL 拉出来的归一化。

    peewee ListField 已经会把 LONGTEXT JSON 反序列化成 Python list，所以
    多数情况进来直接是 list；空 / None / 非 list 都视作空列表。
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x is not None]
    if isinstance(raw, str):
        # 兜底：peewee 反序列化失败、或老数据手写过 raw string
        s = raw.strip()
        if not s or s == "[]":
            return []
        try:
            import json as _json
            v = _json.loads(s)
            if isinstance(v, list):
                return [str(x) for x in v if x is not None]
        except Exception:
            pass
    return []


def _norm_str(raw: Any) -> str:
    """ext_json 这类 free-form 字符串字段的归一化；None → ''；非 str → str()。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    return str(raw)


# ── 字段注册表 ───────────────────────────────────────────────────────────
# 加新字段在这里追加一行；refresh_doc_fields 端点自动覆盖。
# 同时记得在 `common/doc_store/milvus_conn.py::_optional_field_specs` 加
# Milvus schema 项，以便新 collection / Milvus 2.5+ 老 collection 自动带字段。
DOC_LEVEL_SYNC_FIELDS: List[Dict[str, Any]] = [
    {
        # 业务标签
        "name": "tags",
        "mysql_col": "tags",
        "es_field": "tag_kwd",
        "type": "list_str",
        "normalize_mysql": _norm_list_str,
    },
    {
        # 客户人工编辑标签
        "name": "customer_tags",
        "mysql_col": "customer_tags",
        "es_field": "customer_tag_kwd",
        "type": "list_str",
        "normalize_mysql": _norm_list_str,
    },
    {
        # 自由文本扩展字段
        "name": "ext_json",
        "mysql_col": "ext_json",
        "es_field": "ext_tks",
        "type": "str",
        "normalize_mysql": _norm_str,
    },
]


def _aggregate_es_value(spec: Dict, hits: List[Dict]) -> Any:
    """把同一 doc 的多个 chunk 在 ES 里的字段值聚合成可比较的形态：
    - list_str: 全 chunk union → sorted 去重；缺字段视作空 list
    - str    : 第一条非空 chunk 的值；list 兜底用空格 join
    """
    if spec["type"] == "list_str":
        bag: set = set()
        for hit in hits:
            v = (hit.get("_source") or {}).get(spec["es_field"])
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, str):
                        bag.add(x)
        return sorted(bag)
    # str
    for hit in hits:
        v = (hit.get("_source") or {}).get(spec["es_field"])
        if isinstance(v, list):
            v = " ".join(str(x) for x in v)
        elif v is None:
            v = ""
        elif not isinstance(v, str):
            v = str(v)
        if v:
            return v
    return ""


def _normalize_for_compare(spec: Dict, value: Any) -> Any:
    """MySQL 归一化值在比较前的等价转换：list_str → sorted/dedup；str → as-is。"""
    if spec["type"] == "list_str":
        return sorted(set(value or []))
    return value or ""


def _list_target_docs(tenant_id: str, kb_ids: Optional[List[str]], doc_ids: Optional[List[str]]):
    """按 tenant + 可选 kb_ids + 可选 doc_ids 列出目标 doc。

    返回 list of (doc_id, kb_id, mysql_field_values_dict)。
    select 限定到 DOC_LEVEL_SYNC_FIELDS 用到的列 + id + kb_id，避免拉整行。
    """
    from api.db.db_models import Document, Knowledgebase
    cols = [Document.id, Document.kb_id]
    for spec in DOC_LEVEL_SYNC_FIELDS:
        cols.append(getattr(Document, spec["mysql_col"]))
    q = Document.select(*cols).join(
        Knowledgebase, on=(Knowledgebase.id == Document.kb_id)
    ).where(Knowledgebase.tenant_id == tenant_id)
    if kb_ids:
        q = q.where(Document.kb_id.in_(kb_ids))
    if doc_ids:
        q = q.where(Document.id.in_(doc_ids))
    return list(q)


def _read_es_chunks_per_doc(es_index: str, doc_ids: List[str], es_fields: List[str]) -> Dict[str, List[Dict]]:
    """一次 search 拉一批 doc 的 chunk + 关心的字段，按 doc_id 分桶返回。

    用于 dry-run 时高效聚合每 doc 的 ES 当前值。size=10000 是 ES 默认上限，
    单批内 chunk 不会超（647 个 doc × ~100 chunk 每 doc 早已远超），所以分批传 doc_ids。
    """
    out: Dict[str, List[Dict]] = {d: [] for d in doc_ids}
    if not hasattr(settings.docStoreConn, "es") or not doc_ids:
        return out
    body = {
        "query": {"bool": {"filter": [{"terms": {"doc_id": doc_ids}}]}},
        "_source": ["doc_id"] + list(es_fields),
        "size": 10000,
    }
    try:
        resp = settings.docStoreConn.es.search(index=es_index, body=body, request_timeout=60)
    except Exception as e:
        logger.warning(f"[refresh_doc_fields] _read_es_chunks_per_doc batch failed: {e}")
        return out
    for hit in resp["hits"]["hits"]:
        d = (hit.get("_source") or {}).get("doc_id")
        if d in out:
            out[d].append(hit)
    return out


def _refresh_doc_fields_impl(
    tenant_id: str,
    kb_ids: Optional[List[str]],
    doc_ids: Optional[List[str]],
    fields: List[Dict],
    rebuild_milvus: bool,
    dry_run: bool,
) -> Dict[str, Any]:
    """三阶段 reconcile worker。绝不抛错，所有失败都收集到 phase['errors'] 返回。"""
    t0 = time.time()
    field_names = [f["name"] for f in fields]
    es_field_names = [f["es_field"] for f in fields]
    es_index = search.index_name(tenant_id)

    out: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "scope": {
            "kb_ids": kb_ids, "doc_ids": doc_ids, "fields": field_names,
        },
        "es_index": es_index,
        "dry_run": dry_run,
        "rebuild_milvus": rebuild_milvus,
        "phase1_mysql_to_es": {},
        "phase2_drop_milvus": {},
        "phase3_es_to_milvus": {},
        "duration_sec": 0.0,
    }

    # ── 收集 docs ──────────────────────────────────────────────
    try:
        docs = _list_target_docs(tenant_id, kb_ids, doc_ids)
    except Exception as e:
        out["phase1_mysql_to_es"] = {"error": f"list_target_docs failed: {e}"}
        out["duration_sec"] = round(time.time() - t0, 2)
        return out

    # ── Phase 1: MySQL → ES ────────────────────────────────────
    p1: Dict[str, Any] = {
        "total_docs": len(docs),
        "checked_docs": 0,
        "drift_docs": 0,
        "updated_docs": 0,
        "skipped_no_chunks_docs": 0,
        "by_field_drift": {f["name"]: 0 for f in fields},
        "errors": [],
    }
    # 分批拉 ES。size=10000 是 ES 默认上限，BATCH * 平均 chunk 数 必须 < 10000；
    # BATCH=20 在 chunk/doc < 500 时安全（覆盖绝大多数文档）；超大文档（>500 chunks）
    # 个别批次仍可能截断 → 偶发 drift 误判 → 多写一次 update_by_query，
    # 不会数据 corrupt（update_by_query 写整 doc 所有 chunk）。
    BATCH = 20
    for i in range(0, len(docs), BATCH):
        batch_docs = docs[i:i + BATCH]
        batch_doc_ids = [d.id for d in batch_docs]
        es_chunks_by_doc = _read_es_chunks_per_doc(es_index, batch_doc_ids, es_field_names)
        for doc in batch_docs:
            p1["checked_docs"] += 1
            chunks = es_chunks_by_doc.get(doc.id, [])
            if not chunks:
                # ES 里这个 doc 一个 chunk 都没有 —— 没法 update_by_query；
                # 通常是 doc 还没解析或 chunks 被删了。Phase 1 跳过；Phase 3 sync 也无数据可写。
                p1["skipped_no_chunks_docs"] += 1
                continue

            update_payload: Dict[str, Any] = {}
            for spec in fields:
                mysql_val = spec["normalize_mysql"](getattr(doc, spec["mysql_col"], None))
                mysql_cmp = _normalize_for_compare(spec, mysql_val)
                es_cmp = _aggregate_es_value(spec, chunks)
                if mysql_cmp != es_cmp:
                    update_payload[spec["es_field"]] = mysql_val
                    p1["by_field_drift"][spec["name"]] += 1

            if not update_payload:
                continue
            p1["drift_docs"] += 1

            if not dry_run:
                try:
                    settings.docStoreConn.update(
                        {"doc_id": doc.id, "kb_id": doc.kb_id},
                        update_payload,
                        es_index,
                        doc.kb_id,
                    )
                    p1["updated_docs"] += 1
                except Exception as e:
                    p1["errors"].append({"doc_id": doc.id, "err": str(e)})
                    logger.error(f"[refresh_doc_fields] phase1 update doc={doc.id} failed: {e}")

    out["phase1_mysql_to_es"] = p1

    # ── ES refresh：必须在 Phase 3 之前 ───────────────────────────
    # update_by_query 默认 refresh=False，phase3 立刻 scroll 会读到"半新半旧"
    # 状态 → 部分 chunk 已 refresh 出新 customer_tag_kwd、部分还是旧值，
    # Milvus 端写进去的就是 mixed 数据。bulk_update_tags 的链路在
    # sync_milvus_after_tag_update 入口已经做过同样的 refresh，这里复用同款保护。
    if not dry_run and p1.get("updated_docs", 0) > 0 and hasattr(settings.docStoreConn, "es"):
        try:
            settings.docStoreConn.es.indices.refresh(index=es_index)
            logger.info(f"[refresh_doc_fields] refreshed ES index {es_index} after phase1 ({p1['updated_docs']} docs updated)")
        except Exception as e:
            logger.warning(f"[refresh_doc_fields] ES refresh failed (continuing, phase3 may read stale data): {e}")

    # ── Phase 2: drop Milvus collections (optional) ────────────
    p2: Dict[str, Any] = {"executed": False}
    if rebuild_milvus:
        if not settings.milvusConn or not settings.milvusConn.enabled:
            p2 = {"executed": False, "skipped_reason": "milvusConn disabled"}
        else:
            try:
                cols = settings.milvusConn._list_tenant_collections(tenant_id)
            except Exception as e:
                cols = []
                logger.warning(f"[refresh_doc_fields] phase2 list collections failed: {e}")
            if dry_run:
                p2 = {"executed": False, "would_drop": cols, "reason": "dry_run"}
            else:
                try:
                    from pymilvus import utility
                    alias = settings.milvusConn.alias
                    dropped: List[str] = []
                    errors: List[Dict] = []
                    for cn in cols:
                        try:
                            utility.drop_collection(cn, using=alias)
                            dropped.append(cn)
                            logger.warning(f"[refresh_doc_fields] phase2 dropped collection {cn}")
                        except Exception as e:
                            errors.append({"collection": cn, "err": str(e)})
                            logger.error(f"[refresh_doc_fields] phase2 drop {cn} failed: {e}")
                    # 清理 milvusConn 进程内的 ensure / unsupported 缓存，避免后续 sync 误以为字段缺
                    for fname in list(settings.milvusConn._field_ensured.keys()):
                        settings.milvusConn._field_ensured[fname] -= set(dropped)
                    for fname in list(settings.milvusConn._field_unsupported.keys()):
                        settings.milvusConn._field_unsupported[fname] -= set(dropped)
                    p2 = {"executed": True, "dropped_collections": dropped, "errors": errors}
                except Exception as e:
                    p2 = {"executed": False, "err": f"drop loop failed: {e}"}
                    logger.error(f"[refresh_doc_fields] phase2 failed: {e}")
    else:
        p2 = {"executed": False, "skipped_reason": "rebuild_milvus=false"}
    out["phase2_drop_milvus"] = p2

    # ── Phase 3: ES → Milvus ───────────────────────────────────
    p3: Dict[str, Any] = {"executed": False}
    if not settings.milvusConn or not settings.milvusConn.enabled:
        p3 = {"executed": False, "skipped_reason": "milvusConn disabled"}
    elif dry_run:
        # 估算 chunk 数（按 kb_ids / doc_ids 限定）
        try:
            filters = []
            if kb_ids:
                filters.append({"terms": {"kb_id": kb_ids}})
            if doc_ids:
                filters.append({"terms": {"doc_id": doc_ids}})
            count_body = {"query": {"bool": {"filter": filters}} if filters else {"match_all": {}}}
            n = settings.docStoreConn.es.count(index=es_index, body=count_body)["count"]
            p3 = {"executed": False, "estimated_chunks": n, "reason": "dry_run"}
        except Exception as e:
            p3 = {"executed": False, "estimated_chunks": "unknown", "err": str(e)}
    else:
        try:
            r = sync_chunks_to_milvus(tenant_id, kb_ids=kb_ids, doc_ids=doc_ids)
            p3 = {"executed": True, **r}
        except Exception as e:
            p3 = {"executed": False, "err": str(e)}
            logger.error(f"[refresh_doc_fields] phase3 failed: {e}")
    out["phase3_es_to_milvus"] = p3

    out["duration_sec"] = round(time.time() - t0, 2)
    return out


def _resolve_tenant_scope(
    explicit_tenant_id: str,
    kb_ids: Optional[List[str]],
    all_tenants_flag: bool,
) -> Dict[str, Any]:
    """根据请求参数解析 (tenant_ids, tenant_kb_filter)。

    优先级：
    1. 显式 ``tenant_id`` → 单租户，使用传入的 kb_ids（不再反查）
    2. 仅 ``kb_ids`` → 反查每个 KB 的 tenant，按 tenant 分桶 kb_ids（多租户也支持）
    3. ``all_tenants=true`` → 全租户（kb_ids / doc_ids 仍透传到每个 tenant）
    4. 都没传 → ``error``，避免空 curl 误打全量

    返回:
    - ``ok``=True/False
    - ``error``: 错误消息（ok=False 时）
    - ``tenant_ids``: list[str]
    - ``tenant_kb_filter``: dict[tenant_id, list[kb_id]] 或 None（None = 各 tenant 共用同一份 kb_ids）
    """
    if explicit_tenant_id:
        return {"ok": True, "tenant_ids": [explicit_tenant_id], "tenant_kb_filter": None}

    if kb_ids:
        from api.db.services.knowledgebase_service import KnowledgebaseService
        kbs = list(KnowledgebaseService.get_by_ids(kb_ids))
        found = {kb.id: kb.tenant_id for kb in kbs}
        missing = [k for k in kb_ids if k not in found]
        if missing:
            return {"ok": False, "error": f"unknown kb_ids: {missing}"}
        tenant_kb_filter: Dict[str, List[str]] = {}
        for kid, tid in found.items():
            tenant_kb_filter.setdefault(tid, []).append(kid)
        return {
            "ok": True,
            "tenant_ids": sorted(tenant_kb_filter.keys()),
            "tenant_kb_filter": tenant_kb_filter,
        }

    if all_tenants_flag:
        ids = list_all_tenant_ids() or []
        if not ids:
            return {"ok": False, "error": "all_tenants=true but no ragflow_* indices found"}
        return {"ok": True, "tenant_ids": ids, "tenant_kb_filter": None}

    return {
        "ok": False,
        "error": "must provide one of: tenant_id, kb_ids, or all_tenants=true",
    }


@manager.route("/maintenance/refresh_doc_fields", methods=["POST"])  # noqa: F821
@login_required
async def refresh_doc_fields():
    """三层数据 reconcile：MySQL → ES → Milvus，**多租户**。

    Request body:
    {
        "tenant_id":      "xxx",        // 可选；显式单租户
        "kb_ids":         ["..."],      // 可选；只传 kb_ids 时自动反查 tenant（支持跨租户）
        "all_tenants":    false,        // 可选；都不传时必须显式 true，防止空 curl 误打全量
        "doc_ids":        ["..."],      // 可选；进一步限定到具体 doc
        "fields":         ["customer_tags"],  // 可选；不传 = 注册表全部
        "rebuild_milvus": false,         // 可选；true = drop tenant 所有 collection 后再 sync
        "dry_run":        false,         // 可选，**默认 false**（直接执行）；想先查看影响传 true
        "confirm_token":  "t1,t2"        // 仅 rebuild_milvus + 非 dry_run 必填，
                                         // 必须 == sorted(tenant_ids).join(",")
    }

    Response data:
    {
      "scope": {
        "explicit_tenant_id": "...", "kb_ids": [...], "doc_ids": [...],
        "all_tenants": false, "fields": [...],
        "resolved_tenant_ids": ["t1","t2"],
        "tenant_kb_filter": {"t1": ["kb1"]}     // 仅按 kb_ids 反查时填
      },
      "dry_run": false, "rebuild_milvus": false,
      "tenants": [
        {
          "tenant_id": "t1", "scope": {...}, "es_index": "ragflow_t1",
          "phase1_mysql_to_es": {
            "total_docs": 647, "checked_docs": 647, "drift_docs": 12,
            "updated_docs": 12, "skipped_no_chunks_docs": 5,
            "by_field_drift": {"customer_tags": 12, "tags": 0, "ext_json": 0},
            "errors": []
          },
          "phase2_drop_milvus": {"executed": false, "skipped_reason": "rebuild_milvus=false"},
          "phase3_es_to_milvus": {"executed": true, "total": 62089, "success": 62089, ...},
          "duration_sec": 612.34
        }
      ],
      "summary": {
        "tenants_processed": 1,
        "phase1_total_drift_docs": 12,
        "phase1_total_updated_docs": 12,
        "phase2_total_collections_dropped": 0,
        "phase3_total_chunks_synced": 62089
      },
      "duration_sec": 612.50
    }

    典型用法：
    - **小范围测试**（推荐起步）：
      ``{"kb_ids":["<one_test_kb>"]}`` → 反查到 1 个 tenant，仅推 ES + sync Milvus，**不 drop**
    - **小范围 + 重建 Milvus**（drop 影响整 tenant，仅作小流量验证）：
      ``{"kb_ids":["<one_test_kb>"], "rebuild_milvus":true, "confirm_token":"<tenant>"}``
    - **全量刷新**：``{"all_tenants":true}`` → 全租户跑 phase1+3
    - **全量重建 Milvus**（务必维护窗口）：
      ``{"all_tenants":true, "rebuild_milvus":true, "confirm_token":"t1,t2,..."}``

    ⚠️ Phase 2 (drop) 是 **tenant 级** 而非 KB 级 —— 因为 Milvus collection 命名是
    ``ragflow_<tenant>_d<dim>``，不存在 KB 级 collection。即使你只传了一个 KB 的
    kb_ids 限定 phase1+3 范围，phase2 仍会 drop 整 tenant 的 collection，
    **该 tenant 其它 KB 的检索在 sync 完成前会全部返回空**。

    字段扩展：在 ``DOC_LEVEL_SYNC_FIELDS`` 注册表里追加一行即可，端点自动覆盖。
    """
    req = (await get_request_json()) or {}
    explicit_tenant_id = (req.get("tenant_id") or "").strip()
    kb_ids = req.get("kb_ids") or None
    doc_ids = req.get("doc_ids") or None
    all_tenants_flag = bool(req.get("all_tenants", False))

    if kb_ids is not None and not isinstance(kb_ids, list):
        return get_json_result(code=RetCode.ARGUMENT_ERROR, message="kb_ids must be list")
    if doc_ids is not None and not isinstance(doc_ids, list):
        return get_json_result(code=RetCode.ARGUMENT_ERROR, message="doc_ids must be list")

    requested = req.get("fields")
    if requested is None:
        fields = list(DOC_LEVEL_SYNC_FIELDS)
    else:
        if not isinstance(requested, list):
            return get_json_result(code=RetCode.ARGUMENT_ERROR, message="fields must be list")
        valid = {s["name"]: s for s in DOC_LEVEL_SYNC_FIELDS}
        unknown = [f for f in requested if f not in valid]
        if unknown:
            return get_json_result(
                code=RetCode.ARGUMENT_ERROR,
                message=f"unknown fields {unknown}; valid: {list(valid)}",
            )
        fields = [valid[f] for f in requested]

    rebuild_milvus = bool(req.get("rebuild_milvus", False))
    # 默认 false → 直接刷；想先看影响传 dry_run=true
    dry_run = bool(req.get("dry_run", False))
    confirm_token = (req.get("confirm_token") or "").strip()

    # ── 解析 tenant 范围 ──────────────────────────────────────────
    scope = _resolve_tenant_scope(explicit_tenant_id, kb_ids, all_tenants_flag)
    if not scope["ok"]:
        return get_json_result(code=RetCode.ARGUMENT_ERROR, message=scope["error"])
    tenant_ids: List[str] = scope["tenant_ids"]
    tenant_kb_filter: Optional[Dict[str, List[str]]] = scope["tenant_kb_filter"]

    # ── 安全栏：rebuild_milvus + 非 dry_run 必须显式 confirm_token ───
    # confirm_token 必须等于 sorted(tenant_ids).join(",")。多租户也强制对齐，
    # 防止"以为只 drop 一个，结果误带 all_tenants 把其它租户也 drop 了"。
    if rebuild_milvus and not dry_run:
        expected_token = ",".join(sorted(tenant_ids))
        if confirm_token != expected_token:
            return get_json_result(
                code=RetCode.ARGUMENT_ERROR,
                message=(
                    f"rebuild_milvus=true with dry_run=false requires "
                    f"confirm_token == '{expected_token}' "
                    f"(drop collection 不可逆 / 影响整 tenant 检索)"
                ),
            )

    logger.info(
        f"[refresh_doc_fields] start tenants={tenant_ids}, kb_ids={kb_ids}, doc_ids={doc_ids}, "
        f"fields={[f['name'] for f in fields]}, rebuild_milvus={rebuild_milvus}, dry_run={dry_run}"
    )

    def _do():
        t0 = time.time()
        per_tenant: List[Dict[str, Any]] = []
        for tid in tenant_ids:
            effective_kb_ids = tenant_kb_filter[tid] if tenant_kb_filter else kb_ids
            r = _refresh_doc_fields_impl(
                tid, effective_kb_ids, doc_ids, fields, rebuild_milvus, dry_run
            )
            per_tenant.append(r)
        # 聚合 summary
        summary = {
            "tenants_processed": len(per_tenant),
            "phase1_total_drift_docs": sum(
                (r["phase1_mysql_to_es"].get("drift_docs") or 0) for r in per_tenant
            ),
            "phase1_total_updated_docs": sum(
                (r["phase1_mysql_to_es"].get("updated_docs") or 0) for r in per_tenant
            ),
            "phase1_total_skipped_no_chunks": sum(
                (r["phase1_mysql_to_es"].get("skipped_no_chunks_docs") or 0) for r in per_tenant
            ),
            "phase2_total_collections_dropped": sum(
                len(r["phase2_drop_milvus"].get("dropped_collections") or []) for r in per_tenant
            ),
            "phase3_total_chunks_synced": sum(
                (r["phase3_es_to_milvus"].get("success") or 0) for r in per_tenant
            ),
            "phase3_total_chunks_failed": sum(
                (r["phase3_es_to_milvus"].get("failed") or 0) for r in per_tenant
            ),
        }
        return {
            "scope": {
                "explicit_tenant_id": explicit_tenant_id or None,
                "kb_ids": kb_ids,
                "doc_ids": doc_ids,
                "all_tenants": all_tenants_flag,
                "fields": [f["name"] for f in fields],
                "resolved_tenant_ids": tenant_ids,
                "tenant_kb_filter": tenant_kb_filter,
            },
            "dry_run": dry_run,
            "rebuild_milvus": rebuild_milvus,
            "tenants": per_tenant,
            "summary": summary,
            "duration_sec": round(time.time() - t0, 2),
        }

    data = await asyncio.get_event_loop().run_in_executor(None, _do)

    s = data["summary"]
    logger.info(
        f"[refresh_doc_fields] done tenants={tenant_ids}, dry_run={dry_run}, "
        f"p1.drift={s['phase1_total_drift_docs']} updated={s['phase1_total_updated_docs']}, "
        f"p2.dropped={s['phase2_total_collections_dropped']}, "
        f"p3.synced={s['phase3_total_chunks_synced']} failed={s['phase3_total_chunks_failed']}, "
        f"duration={data['duration_sec']}s"
    )
    return get_json_result(data=data)


# qh-fork: 物化字段 has_user_tags 一次性回刷接口
# document.has_user_tags 是 DocumentService.update_by_id 写 tags 时自动算出的物化字段,
# 但老数据 + 外部 SQL/connector 直接 UPDATE document.tags 的路径不走 service,
# 这些 doc 的 has_user_tags 跟实际 tags 不一致。
# 此接口扫一遍 document 表, 按当前 tags 重算 has_user_tags, 仅在值不一致时 UPDATE。
#
# 用法:
#   POST /api/v1/maintenance/refresh_doc_fields_has_user_tags
#   body:
#     {"kb_id": "xxx"}           - 只刷某个 KB
#     {"kb_ids": ["x","y"]}      - 刷一批 KB
#     {}                         - 刷全库 (要求 superuser)
#     {"dry_run": true}          - 只统计不写
#     {"batch_size": 1000}       - 分批 SELECT, 默认 2000, 最大 10000
@manager.route("/maintenance/refresh_doc_fields_has_user_tags", methods=["POST"])  # noqa: F821
@login_required
async def refresh_doc_fields_has_user_tags():
    from api.db.db_models import Document
    from api.db.services.document_service import DocumentService
    from api.db.services.knowledgebase_service import KnowledgebaseService
    from api.common.check_team_permission import check_kb_team_permission
    from api.utils.api_utils import server_error_response

    req = (await get_request_json()) or {}
    kb_id = req.get("kb_id")
    kb_ids = req.get("kb_ids") or None
    if kb_id and kb_ids:
        kb_ids = list(set(kb_ids + [kb_id]))
    elif kb_id:
        kb_ids = [kb_id]
    dry_run = bool(req.get("dry_run", False))
    batch_size = max(1, min(int(req.get("batch_size", 2000)), 10000))

    # 全库刷必须 superuser
    if not kb_ids and not getattr(current_user, "is_superuser", False):
        return get_json_result(
            code=RetCode.PERMISSION_ERROR,
            message="刷全库需要 superuser 权限, 不传 kb_id/kb_ids 时进入全库模式"
        )

    # 单 / 多 KB 模式: 校验权限
    if kb_ids:
        for k in kb_ids:
            ok, _kb = KnowledgebaseService.get_by_id(k)
            if not ok:
                return get_json_result(code=RetCode.NOT_FOUND, message=f"KB {k} not found")
            if not getattr(current_user, "is_superuser", False) and not check_kb_team_permission(_kb, current_user.id):
                return get_json_result(code=RetCode.PERMISSION_ERROR, message=f"No permission for KB {k}")

    def _do():
        scanned = 0
        updated = 0
        # 用 ID 做 cursor 分页, 避免 OFFSET 在大表上的性能问题
        last_id = ""
        while True:
            q = Document.select(Document.id, Document.tags, Document.has_user_tags).where(Document.id > last_id)
            if kb_ids:
                q = q.where(Document.kb_id.in_(kb_ids))
            q = q.order_by(Document.id.asc()).limit(batch_size)
            rows = list(q.dicts())
            if not rows:
                break
            for r in rows:
                tags = r.get("tags") or []
                expected = DocumentService._compute_has_user_tags(tags)
                actual = int(r.get("has_user_tags") or 0)
                if expected != actual:
                    if not dry_run:
                        Document.update(has_user_tags=expected).where(Document.id == r["id"]).execute()
                    updated += 1
            scanned += len(rows)
            last_id = rows[-1]["id"]
        return {
            "scanned": scanned,
            ("would_update" if dry_run else "updated"): updated,
            "kb_ids": kb_ids,
            "dry_run": dry_run,
        }

    try:
        data = await asyncio.get_event_loop().run_in_executor(None, _do)
        logger.info(f"[refresh_doc_fields_has_user_tags] kb_ids={kb_ids} dry_run={dry_run} result={data}")
        return get_json_result(data=data)
    except Exception as e:
        return server_error_response(e)
