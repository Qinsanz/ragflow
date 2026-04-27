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
            "_source": ["kb_id", "doc_id", "tag_kwd", "ext_tks", "knowledge_graph_kwd",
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
        # 同 ES 的全局聚合：tag_kwd 展平 set，ext_json 收 distinct（distinct>1 直接说明不一致）
        "tag_kwd_set": [],
        "ext_json_distinct": [],
        "ext_json_distinct_count": 0,
        "ext_json_field_present": False,  # 老 collection 没这个字段时给前端显式标识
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
    ext_json_set: set = set()
    any_collection_has_ext = False

    first_sample_set = False
    for cname in collections:
        try:
            col = Collection(cname, using=alias)
            col.load()
            schema_fields = {f.name for f in col.schema.fields}
            has_ext = "ext_json" in schema_fields
            if has_ext:
                any_collection_has_ext = True
            output_fields = ["chunk_id", "kb_id", "doc_id", "tag_kwd", "vector"]
            if has_ext:
                output_fields.insert(4, "ext_json")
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
        }

        # 聚合 tag_kwd / ext_json
        for r in rows:
            tk = r.get("tag_kwd") or []
            if isinstance(tk, list):
                for t in tk:
                    if isinstance(t, str):
                        tag_kwd_set.add(t)
            elif isinstance(tk, str) and tk:
                tag_kwd_set.add(tk)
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
        tenant_id (optional): 默认当前登录用户的 tenant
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

    tenant_id = (request.args.get("tenant_id") or current_user.id).strip()
    include_full_vector = (request.args.get("include_full_vector") or "false").lower() == "true"

    def _do():
        mysql_info = _verify_mysql(doc_id)
        es_info = _verify_es(tenant_id, doc_id, include_full_vector)
        milvus_info = _verify_milvus(tenant_id, doc_id, include_full_vector)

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
            "vector_sample": _compare_same_id_vector(es_info, milvus_info, tenant_id, include_full_vector),
            "tags": tags_diff,
            "ext": ext_diff,
        }

        # trim large arrays before returning, 保留前 50 个 id 便于排查即可
        es_info["ids"] = es_info["ids"][:50]
        milvus_info["ids"] = milvus_info["ids"][:50]

        return {
            "tenant_id": tenant_id,
            "doc_id": doc_id,
            "mysql": mysql_info,
            "es": es_info,
            "milvus": milvus_info,
            "diff": diff,
        }

    data = await asyncio.get_event_loop().run_in_executor(None, _do)
    diff = data["diff"]
    logger.info(
        f"[milvus_verify] tenant={tenant_id}, doc_id={doc_id}, "
        f"status={diff['status']}, es={diff['es_total']}, milvus={diff['milvus_total']}, matched={diff['matched']}, "
        f"tags_all_match={diff['tags']['all_match']}, ext_all_match={diff['ext']['all_match']}, "
        f"ext_field_in_milvus={diff['ext']['milvus_field_present']}"
    )
    return get_json_result(data=data)
