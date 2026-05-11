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

import logging
import os
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional
from common import settings
from rag.nlp import search

logger = logging.getLogger(__name__)

# Milvus 标签同步专用后台线程池，**与 RAGFlow 主线程池隔离**。
# 设计取舍：
# - max_workers 故意小（默认 2）：单次 tag sync 含 ES scroll + Milvus upsert
#   + flush，本身耗时几百 ms 到几十秒；并发太高会把 Milvus / ES 打到性能拐点
#   反而拖慢主链路。两个 worker 足够吸收常见的几个并发标签更新；超量自然排队。
# - 通过 MILVUS_TAG_SYNC_WORKERS 环境变量可调（生产想要更高并发可以放大）。
# - daemon 进程退出时丢弃在飞任务：可接受 —— ES 是事实源，ops 用
#   /api/v1/milvus/sync 一行命令就能补刀。
_TAG_SYNC_EXECUTOR = ThreadPoolExecutor(
    max_workers=int(os.getenv("MILVUS_TAG_SYNC_WORKERS", "2") or "2"),
    thread_name_prefix="milvus-tag-sync",
)

# CLI 模式下才额外 print 到 stdout；HTTP/服务场景只走 logger，避免重复日志
_CLI_MODE = False


def _log(msg: str, level: str = "INFO"):
    if _CLI_MODE:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{ts}] [{level}] {msg}", flush=True)
    if level == "ERROR":
        logger.error(msg)
    elif level == "WARNING":
        logger.warning(msg)
    else:
        logger.info(msg)


def sync_chunks_to_milvus(
    tenant_id: str,
    kb_ids: Optional[List[str]] = None,
    doc_ids: Optional[List[str]] = None,
    batch_size: int = 100,
    delay: float = 0.1
) -> dict:
    """
    同步ES中的存量chunk向量数据到Milvus
    直接读取ES中已有的向量数据，不需要重新embedding，零算力消耗
    幂等设计，重复执行会自动覆盖已有数据，不会产生脏数据

    Args:
        tenant_id: 要同步的租户ID
        kb_ids: 可选，指定要同步的知识库ID列表，不传则同步该租户所有知识库
        doc_ids: 可选，指定要同步的文档ID列表，不传则同步所有文档
        batch_size: 每批同步的chunk数量，避免IO压力过大
        delay: 每批同步后的间隔时间（秒），用于限流，避免影响线上业务

    Returns:
        同步结果统计：{total, success, skipped, skipped_breakdown, failed, duration}
        - success: 成功写入 Milvus 的 chunk 数
        - skipped: 按设计不需要向量的 chunk 数（KG 子图元数据、空内容等，非错误）
        - skipped_breakdown: {"kg": x, "empty": y, "other": z}
        - failed: Milvus 写入真失败数（异常或返回 False）
    """
    # ── 前置检查 ──────────────────────────────────────────────
    _empty_result = {"total": 0, "success": 0, "skipped": 0,
                     "skipped_breakdown": {"kg": 0, "empty": 0, "other": 0},
                     "failed": 0, "duration": 0,
                     "dropped_legacy_collections": [],
                     "created_scalar_indexes": {}}

    if not settings.milvusConn or not settings.milvusConn.enabled:
        _log("Milvus is not enabled (milvusConn missing or enabled=False), sync aborted", "ERROR")
        _log("Please check: 1) MILVUS_ENABLED=true environment variable is set 2) pymilvus>=2.4.0 is installed 3) Milvus server is accessible", "ERROR")
        return dict(_empty_result)

    # enabled=True 但当前实际未连上时，主动触发一次重连。失败则中止 sync——
    # 否则会白扫一遍 ES 然后写入全部失败，浪费时间还污染统计。
    if hasattr(settings.milvusConn, "_ensure_connected") and not settings.milvusConn._ensure_connected():
        _log(f"Milvus is enabled but not reachable ({settings.milvusConn.host}:{settings.milvusConn.port}), sync aborted", "ERROR")
        _log("Please check: Milvus container is up and the port is reachable from this process.", "ERROR")
        return dict(_empty_result)

    _log(f"[CHECK] Milvus connection: OK (enabled={settings.milvusConn.enabled}, connected={getattr(settings.milvusConn, '_connected', 'N/A')})")

    if not hasattr(settings.docStoreConn, "es"):
        _log("milvus_sync only supports DOC_ENGINE=elasticsearch. "
             f"Current docStoreConn type={type(settings.docStoreConn).__name__}, sync aborted", "ERROR")
        return dict(_empty_result)

    _log(f"[CHECK] DocStore connection: OK (type={type(settings.docStoreConn).__name__})")

    start_time = time.time()
    total = 0
    success = 0
    failed = 0
    skipped_kg = 0
    skipped_empty = 0
    skipped_other = 0

    def _run_legacy_cleanup() -> List[str]:
        """Drop empty legacy collections for this tenant. Always safe to call."""
        try:
            res = settings.milvusConn.cleanup_empty_legacy_collections(tenant_id) or []
            if res:
                _log(f"[CLEANUP] tenant={tenant_id} dropped empty legacy collections: {res}")
            return res
        except Exception as ce:
            _log(f"[CLEANUP] tenant={tenant_id} cleanup error: {ce}", "WARNING")
            return []

    # ── ES 索引检查 ───────────────────────────────────────────
    es_index = search.index_name(tenant_id)
    _log(f"[ES] Checking index: {es_index}")
    if not settings.docStoreConn.index_exist(es_index, ""):
        _log(f"[ES] Index '{es_index}' does not exist, sync aborted", "ERROR")
        return dict(_empty_result)
    _log(f"[ES] Index '{es_index}' exists: OK")

    # ── 标量索引补建（幂等，已存在则跳过；无 collection 时返回空） ─────
    # 写入端是补建标量索引最合理的入口：每次同步前先确保 kb_id/doc_id/tag_kwd
    # 已建好 INVERTED 索引，避免 Java 检索端用 `kb_id in [...] and doc_id in [...]`
    # 这种过滤表达式时退化成 brute-force pre-filter。
    created_indexes: dict = {}
    try:
        created_indexes = settings.milvusConn.ensure_scalar_indexes(tenant_id) or {}
        if created_indexes:
            for col, fields in created_indexes.items():
                _log(f"[INDEX] {col}: created scalar index on {fields}")
        else:
            _log(f"[INDEX] tenant={tenant_id}: scalar indexes already present (or no collection yet)")
    except Exception as ie:
        _log(f"[INDEX] ensure_scalar_indexes failed (non-fatal): {ie}", "WARNING")

    # ── 可选字段补齐（Milvus 2.5+ add_collection_field，幂等） ──────────
    # 老 collection 升级前可能缺：
    #   - ext_json          （首次扩字段引入）
    #   - customer_tag_kwd  （客户标签上线时新增）
    # 在 sync 入口统一把所有可选字段加上，/api/v1/milvus/sync 一跑就能让历史数据
    # 也带上这些字段，用户不用执行 SQL 也不用 drop & recreate。
    # 老版本 Milvus（<2.5）不支持 AddCollectionField → status=unsupported，
    # 进程内"放弃缓存"会让后续不再重试，不刷日志。
    try:
        opt_field_status = settings.milvusConn.ensure_optional_fields(tenant_id) or {}
        for col, per_field in opt_field_status.items():
            for field, status in per_field.items():
                # log 前缀按字段区分，便于 grep `[OPT-FIELD ext_json]` /
                # `[OPT-FIELD customer_tag_kwd]`
                tag = f"OPT-FIELD {field}"
                if status == "added":
                    _log(f"[{tag}] {col}: added")
                elif status == "unsupported":
                    _log(
                        f"[{tag}] {col}: Milvus server <2.5 (no AddCollectionField). "
                        f"{field} 仅在 ES/MySQL 完整保存；要让 Milvus 副本也带，"
                        f"drop & resync 此 collection 即可。"
                    )
                elif status == "failed":
                    _log(f"[{tag}] {col}: ensure_optional_fields unexpected failure", "WARNING")
                else:
                    _log(f"[{tag}] {col}: already present", "INFO")
    except Exception as ee:
        _log(f"[OPT-FIELD] ensure_optional_fields failed (non-fatal): {ee}", "WARNING")

    # ── 构建查询 ──────────────────────────────────────────────
    query_filters = []
    if kb_ids:
        query_filters.append({"terms": {"kb_id": kb_ids}})
    if doc_ids:
        query_filters.append({"terms": {"doc_id": doc_ids}})

    es_query = {
        "query": {"bool": {"filter": query_filters}} if query_filters else {"match_all": {}},
        "_source": ["kb_id", "doc_id", "tag_kwd", "customer_tag_kwd", "ext_tks", "knowledge_graph_kwd",
                    "content_with_weight", "q_*_vec"]
    }

    _log(f"[SYNC] Start: tenant_id={tenant_id}, kb_ids={kb_ids}, doc_ids={doc_ids}, batch_size={batch_size}, delay={delay}s")

    try:
        # ── Scroll 初始化 ─────────────────────────────────────
        _log(f"[ES] Initializing scroll query on index '{es_index}' ...")
        scroll = settings.docStoreConn.es.search(
            index=es_index,
            body=es_query,
            scroll="5m",
            size=batch_size,
            request_timeout=60
        )
        scroll_id = scroll["_scroll_id"]
        total_hits = scroll["hits"]["total"]["value"] if isinstance(scroll["hits"]["total"], dict) else scroll["hits"]["total"]
        _log(f"[ES] Total chunks found in ES: {total_hits}")

        if total_hits == 0:
            _log(f"[ES] No chunks to sync for tenant '{tenant_id}', skipping", "WARNING")
            settings.docStoreConn.es.clear_scroll(scroll_id=scroll_id)
            r = dict(_empty_result)
            r["duration"] = round(time.time() - start_time, 2)
            r["dropped_legacy_collections"] = _run_legacy_cleanup()
            r["created_scalar_indexes"] = created_indexes
            return r

        batch_num = 0
        while scroll["hits"]["hits"]:
            batch = scroll["hits"]["hits"]
            batch_num += 1
            chunk_batch = []

            for hit in batch:
                source = hit["_source"]
                # ext_tks 在 ES 里是 text 字段，可能存的是 string 或 list of analyzed tokens
                # （取决于 _source 的回填情况），统一拉成 string 喂给 Milvus 的 ext_json VARCHAR。
                _ext = source.get("ext_tks", "")
                if isinstance(_ext, list):
                    _ext = " ".join(str(x) for x in _ext)
                elif _ext is None:
                    _ext = ""
                elif not isinstance(_ext, str):
                    _ext = str(_ext)

                chunk = {
                    "id": hit["_id"],
                    "kb_id": source.get("kb_id", ""),
                    "doc_id": source.get("doc_id", ""),
                    "tag_kwd": source.get("tag_kwd", []),
                    "customer_tag_kwd": source.get("customer_tag_kwd", []) or [],
                    "ext_json": _ext,
                    # 仅用于分类统计，不落 Milvus
                    "_kg_kwd": source.get("knowledge_graph_kwd", ""),
                    "_content_len": len(source.get("content_with_weight", "") or ""),
                }
                vec_fields = [k for k in source if k.startswith("q_") and k.endswith("_vec")]
                for k in vec_fields:
                    chunk[k] = source[k]
                chunk_batch.append(chunk)

            # 首批打印向量字段信息，方便排查维度问题
            if batch_num == 1 and chunk_batch:
                sample = chunk_batch[0]
                vec_keys = [k for k in sample if k.startswith("q_") and k.endswith("_vec")]
                vec_info = {k: len(sample[k]) for k in vec_keys if isinstance(sample[k], list)}
                _log(f"[SAMPLE] First chunk id={sample['id']}, kb_id={sample['kb_id']}, "
                     f"doc_id={sample['doc_id']}, vec_fields={vec_info}")

            # ── 写入 Milvus ───────────────────────────────────
            # 按向量字段分组（不同维度/不同 embedding 模型的 chunk 要分别插入）
            # 没有向量的 chunk 按设计归类为 skipped（非 failed）：
            #   - kg: knowledge_graph_kwd 非空 → GraphRAG 子图元数据，内容是 JSON 图结构，本就无需向量
            #   - empty: content 为空 → 例如 xlsx 空表头，内容本就为空
            #   - other: 其他异常缺失（少见，保留排查用）
            groups = defaultdict(list)
            batch_skipped_kg = 0
            batch_skipped_empty = 0
            batch_skipped_other = 0
            for c in chunk_batch:
                vf = next((k for k in c if k.startswith("q_") and k.endswith("_vec")), None)
                has_vec = vf and isinstance(c[vf], list) and c[vf]
                # 清掉统计用字段，避免污染 Milvus 写入
                kg_kwd = c.pop("_kg_kwd", "")
                content_len = c.pop("_content_len", 0)
                if has_vec:
                    groups[vf].append(c)
                elif kg_kwd:
                    batch_skipped_kg += 1
                elif content_len == 0:
                    batch_skipped_empty += 1
                else:
                    batch_skipped_other += 1
                    # 这类是“非 KG、非空内容、却没向量”的异常 chunk（embedding 漏跑/字段名拼错/历史脏数据）
                    # 单独打 WARNING 把 id 暴露出来，便于回溯具体文档
                    _log(f"[OTHER] no-vec but non-empty content: chunk_id={c.get('id')}, "
                         f"kb_id={c.get('kb_id')}, doc_id={c.get('doc_id')}, "
                         f"content_len={content_len}", "WARNING")

            batch_skipped = batch_skipped_kg + batch_skipped_empty + batch_skipped_other
            batch_success = 0
            batch_failed = 0

            for vf, group in groups.items():
                try:
                    ok = settings.milvusConn.insert(tenant_id, group)
                    if ok:
                        batch_success += len(group)
                    else:
                        batch_failed += len(group)
                        _log(f"[MILVUS] Batch #{batch_num} group '{vf}' ({len(group)} chunks): "
                             f"insert() returned False, see milvus_conn logs", "ERROR")
                except Exception as e:
                    batch_failed += len(group)
                    _log(f"[MILVUS] Batch #{batch_num} group '{vf}' ({len(group)} chunks): "
                         f"exception: {e}", "ERROR")

            success += batch_success
            failed += batch_failed
            skipped_kg += batch_skipped_kg
            skipped_empty += batch_skipped_empty
            skipped_other += batch_skipped_other
            total += batch_success + batch_failed + batch_skipped

            pct = (100 * total // total_hits) if total_hits else 100
            level = "ERROR" if batch_failed else "INFO"
            skip_parts = []
            if batch_skipped_kg:
                skip_parts.append(f"kg={batch_skipped_kg}")
            if batch_skipped_empty:
                skip_parts.append(f"empty={batch_skipped_empty}")
            if batch_skipped_other:
                skip_parts.append(f"other={batch_skipped_other}")
            skip_str = f" skipped={batch_skipped} ({', '.join(skip_parts)})" if batch_skipped else ""
            _log(f"[MILVUS] Batch #{batch_num}: success={batch_success}, failed={batch_failed}"
                 f"{skip_str} | "
                 f"progress={total}/{total_hits} ({pct}%) | "
                 f"cum success={success}, failed={failed}, "
                 f"skipped={skipped_kg + skipped_empty + skipped_other}", level)

            if delay > 0 and len(batch) == batch_size:
                time.sleep(delay)

            # ── 下一页 ────────────────────────────────────────
            try:
                scroll = settings.docStoreConn.es.scroll(scroll_id=scroll_id, scroll="5m")
                scroll_id = scroll["_scroll_id"]
            except Exception as e:
                _log(f"[ES] Scroll error, stopping: {e}", "ERROR")
                break

        # 清理 scroll
        try:
            settings.docStoreConn.es.clear_scroll(scroll_id=scroll_id)
            _log("[ES] Scroll context cleared")
        except Exception:
            pass

    except Exception as e:
        _log(f"[SYNC] Unexpected error: {e}", "ERROR")
        logger.error("Sync failed", exc_info=True)

    # ── 顺手清理：丢弃本租户已无数据的遗留 collection（无 _d{dim} 后缀的旧版本集合） ──
    # 这些集合会让 verify/diff 输出多出一行 count=0 的 noise，而且 legacy schema
    # 与新的 per-dim 写入路径不兼容，留着没用。非空的会保留并打 warning。
    dropped_legacy: List[str] = _run_legacy_cleanup()

    # ── 强制 flush 让本次 upsert 立即对 search/query 可见 ──
    # Milvus upsert 默认进 growing segment，autoflush 间隔几十秒级，期间 Attu / Java
    # 检索可能看到旧数据。两个 caller（/api/v1/milvus/sync 手工兜底、
    # sync_milvus_after_tag_update 标签更新自动同步）都期望"调完立刻可见"，所以
    # 在 sync 收尾统一 flush 一次。flush 会 seal 当前 segment（约 300ms-1s），对
    # 标签更新这种 admin/低频操作可接受；不要在 task_executor 这种每 chunk 写入的
    # hot path 里调，会产出大量小 segment 影响检索。
    if success > 0:
        try:
            settings.milvusConn.flush_tenant_collections(tenant_id)
        except Exception as fe:
            _log(f"[FLUSH] tenant={tenant_id} failed (non-fatal): {fe}", "WARNING")

    duration = round(time.time() - start_time, 2)
    skipped = skipped_kg + skipped_empty + skipped_other
    skip_detail = f" (kg={skipped_kg}, empty={skipped_empty}, other={skipped_other})" if skipped else ""
    _log(f"[DONE] tenant={tenant_id} | total={total}, success={success}, "
         f"skipped={skipped}{skip_detail}, failed={failed}, duration={duration}s")

    return {
        "total": total,
        "success": success,
        "skipped": skipped,
        "skipped_breakdown": {
            "kg": skipped_kg,
            "empty": skipped_empty,
            "other": skipped_other,
        },
        "failed": failed,
        "duration": duration,
        "dropped_legacy_collections": dropped_legacy,
        "created_scalar_indexes": created_indexes,
    }


def submit_milvus_tag_sync(
    tenant_id: str,
    kb_id: Optional[str] = None,
    doc_ids: Optional[List[str]] = None,
) -> None:
    """Fire-and-forget：把 Milvus 标签同步丢进后台线程池，**立即返回**。

    用于 update_tags / bulk_update_tags / rm_tags / rename_tag 这类用户接口 —
    ES 改完即可 200 返回，Milvus 同步（ES refresh → scroll → upsert → flush，
    大文档可能 10-30 秒）在后台慢慢做，**用户不会感知卡顿**。

    失败语义：
    - 单次同步内部异常 → :func:`sync_milvus_after_tag_update` 自己吞掉打 ERROR log
    - 线程池 submit 失败（关闭 / 队列满）→ 这里吞掉打 ERROR log
    - 进程退出导致在飞同步丢失 → ES 是事实源，ops 用 /api/v1/milvus/sync 补刀
    - 任何情况都不抛错给调用方，调用方不必 try / except

    并发与排队：
    - 后台池 max_workers 默认 2（{@code MILVUS_TAG_SYNC_WORKERS} 环境变量可调）
    - 超过即排队，避免并发过高把 Milvus / ES 打到性能拐点
    """
    try:
        _TAG_SYNC_EXECUTOR.submit(
            sync_milvus_after_tag_update, tenant_id, kb_id, doc_ids
        )
        logger.debug(
            "[milvus tag sync] submitted async: "
            f"tenant={tenant_id}, kb={kb_id}, "
            f"docs={(len(doc_ids) if doc_ids else 'all')}"
        )
    except Exception as e:
        logger.error(
            f"[milvus tag sync] submit FAILED (non-fatal): tenant={tenant_id}, "
            f"kb={kb_id}, docs={(len(doc_ids) if doc_ids else 'all')}: {e}",
            exc_info=True,
        )


def sync_milvus_after_tag_update(
    tenant_id: str,
    kb_id: Optional[str] = None,
    doc_ids: Optional[List[str]] = None,
) -> None:
    """ES 标签更新后回写 Milvus（best-effort，**绝不抛错**，不影响主流程）。

    .. note::
        生产代码请用 :func:`submit_milvus_tag_sync` 异步提交，本函数是 worker，
        会同步阻塞执行（含 ES scroll + Milvus upsert + flush）。直接调用只在
        排查问题或单元测试场景使用。

    复用 :func:`sync_chunks_to_milvus`：从 ES 拉 chunk 的最新 tag_kwd + 向量，
    upsert 到 Milvus（按 chunk_id 幂等）。所以调用约定是 **ES 更新先成功，
    然后调本函数**，Milvus 自然拿到新 tag。

    Args:
        tenant_id: 必填租户 ID
        kb_id:    可选；不传则按 doc_ids 限定（用于 bulk_update_tags 这类
                  跨多个 KB 的接口，但目前调用方都能拿到 kb_id，建议传）
        doc_ids:  可选；指定文档列表（bulk_update_tags / update_tags 已知 doc_id 时用）
                  None + kb_id 给出 → 同步整个 KB（rm_tags / rename_tags 用）

    使用约束：
    - **必须在 ES 更新成功后调用**：本函数从 ES 读 tag_kwd，ES 还没改 = 同步白做
    - 任何异常（Milvus 连不上、ES 查询失败、写入超时）都被吞掉只 log，调用方
      不需要 try/except；调用方继续返回 200 即可
    - 同步范围越大越慢（rm_tags 整 KB 走全量 scroll），调用方根据语义决定粒度
    - 不要在 hot path 调用（检索期）：本函数会触发 ES scroll + Milvus upsert
    """
    try:
        if not getattr(settings, "milvusConn", None) or not settings.milvusConn.enabled:
            logger.debug(
                "[milvus tag sync] Milvus disabled, skip "
                f"(tenant={tenant_id}, kb={kb_id}, docs={len(doc_ids) if doc_ids else 'all'})"
            )
            return

        # 强制 ES 刷新：调用方刚跑完 docStoreConn.update_by_query（refresh=False），
        # 不显式刷新的话，紧接着的 scroll 读到的是"半新半旧"状态 —— 部分 shard 已
        # refresh 出新 tag_kwd、部分还是旧值，sync 把这种 mixed 状态写进 Milvus
        # 后就形成"同一 doc_id 下部分 chunk 有标签 2、部分没有"的不一致数据。
        # 这一步把不一致挡在 sync 入口处。
        if hasattr(settings.docStoreConn, "es"):
            try:
                from rag.nlp import search as _search
                settings.docStoreConn.es.indices.refresh(index=_search.index_name(tenant_id))
            except Exception as re:
                logger.warning(f"[milvus tag sync] ES refresh failed (continuing): {re}")

        kb_ids = [kb_id] if kb_id else None
        result = sync_chunks_to_milvus(
            tenant_id,
            kb_ids=kb_ids,
            doc_ids=doc_ids,
        )
        success = result.get("success", 0)
        failed = result.get("failed", 0)
        # failed > 0 是 Milvus 写入真失败（异常或返回 False），需要 ops 关注；
        # 其它情况（success/skipped）属于正常路径，info 级别即可。
        if failed:
            logger.error(
                f"[milvus tag sync] PARTIAL FAIL tenant={tenant_id}, kb={kb_id}, "
                f"docs={(len(doc_ids) if doc_ids else 'all')}, "
                f"success={success}, failed={failed} → 用 /api/v1/milvus/sync 重跑"
            )
        else:
            logger.info(
                f"[milvus tag sync] OK tenant={tenant_id}, kb={kb_id}, "
                f"docs={(len(doc_ids) if doc_ids else 'all')}, success={success}"
            )
    except Exception as e:
        # 永不抛出 —— 业务侧 ES 已经更新成功，Milvus 同步是兜底；
        # 失败时打 ERROR 让 ops 能在日志里 grep 出来手工 /api/v1/milvus/sync
        logger.error(
            f"[milvus tag sync] FAILED (non-fatal) tenant={tenant_id}, kb={kb_id}, "
            f"docs={(len(doc_ids) if doc_ids else 'all')}: {e}",
            exc_info=True,
        )


# ── ext_json 同步 ────────────────────────────────────────────────────────────
# 与 tag sync 共用一个独立后台池，逻辑上同一类"管理面用户接口触发的副本回写"，
# 但占用单独池避免被 tag sync 长任务阻塞。
_EXT_SYNC_EXECUTOR = ThreadPoolExecutor(
    max_workers=int(os.getenv("MILVUS_EXT_SYNC_WORKERS", "2") or "2"),
    thread_name_prefix="milvus-ext-sync",
)


def submit_milvus_ext_sync(
    tenant_id: str,
    kb_id: Optional[str] = None,
    doc_ids: Optional[List[str]] = None,
) -> None:
    """Fire-and-forget：把 Milvus ext_json 副本同步丢进后台线程池，**立即返回**。

    用于 update_ext / bulk_update_ext。语义和 ``submit_milvus_tag_sync`` 一致：
    ES 改完即可 200 返回，Milvus 同步在后台慢慢做。

    失败语义、并发模型同 tag sync。任何异常都被吞掉，绝不抛给调用方。
    """
    try:
        _EXT_SYNC_EXECUTOR.submit(
            sync_milvus_after_ext_update, tenant_id, kb_id, doc_ids
        )
        logger.debug(
            "[milvus ext sync] submitted async: "
            f"tenant={tenant_id}, kb={kb_id}, "
            f"docs={(len(doc_ids) if doc_ids else 'all')}"
        )
    except Exception as e:
        logger.error(
            f"[milvus ext sync] submit FAILED (non-fatal): tenant={tenant_id}, "
            f"kb={kb_id}, docs={(len(doc_ids) if doc_ids else 'all')}: {e}",
            exc_info=True,
        )


def sync_milvus_after_ext_update(
    tenant_id: str,
    kb_id: Optional[str] = None,
    doc_ids: Optional[List[str]] = None,
) -> None:
    """ES ext_tks 更新后回写 Milvus 的 ext_json 字段（best-effort，绝不抛错）。

    复用 :func:`sync_chunks_to_milvus`：从 ES 拉 chunk 的最新 ext_tks + 向量，
    upsert 到 Milvus（按 chunk_id 幂等）。所以调用约定是 **ES 更新先成功，
    然后调本函数**。

    超过 64KB 的 ext_json 在 :func:`MilvusConnection.insert` 里截断到 65530，
    并打 WARN log；MySQL/ES 仍保留完整内容，**不影响业务侧检索**。
    """
    try:
        if not getattr(settings, "milvusConn", None) or not settings.milvusConn.enabled:
            logger.debug(
                "[milvus ext sync] Milvus disabled, skip "
                f"(tenant={tenant_id}, kb={kb_id}, docs={len(doc_ids) if doc_ids else 'all'})"
            )
            return

        # 强制 ES 刷新，原因同 sync_milvus_after_tag_update
        if hasattr(settings.docStoreConn, "es"):
            try:
                from rag.nlp import search as _search
                settings.docStoreConn.es.indices.refresh(index=_search.index_name(tenant_id))
            except Exception as re:
                logger.warning(f"[milvus ext sync] ES refresh failed (continuing): {re}")

        kb_ids = [kb_id] if kb_id else None
        result = sync_chunks_to_milvus(
            tenant_id,
            kb_ids=kb_ids,
            doc_ids=doc_ids,
        )
        success = result.get("success", 0)
        failed = result.get("failed", 0)
        if failed:
            logger.error(
                f"[milvus ext sync] PARTIAL FAIL tenant={tenant_id}, kb={kb_id}, "
                f"docs={(len(doc_ids) if doc_ids else 'all')}, "
                f"success={success}, failed={failed} → 用 /api/v1/milvus/sync 重跑"
            )
        else:
            logger.info(
                f"[milvus ext sync] OK tenant={tenant_id}, kb={kb_id}, "
                f"docs={(len(doc_ids) if doc_ids else 'all')}, success={success}"
            )
    except Exception as e:
        logger.error(
            f"[milvus ext sync] FAILED (non-fatal) tenant={tenant_id}, kb={kb_id}, "
            f"docs={(len(doc_ids) if doc_ids else 'all')}: {e}",
            exc_info=True,
        )


_TENANT_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


def list_all_tenant_ids() -> List[str]:
    """从ES中枚举所有 ragflow_{tenant_id} 索引，返回 tenant_id 列表

    只接受真正的租户 chunk 索引（ragflow_<32位hex>），排除派生索引：
    - ragflow_doc_meta_*  文档元数据
    - ragflow_kg_*        GraphRAG 图数据
    - 其他带下划线的派生索引
    """
    _log("[ES] Listing all ragflow_* indices ...")
    try:
        indices = settings.docStoreConn.es.indices.get_alias(index="ragflow_*")
        tenant_ids = []
        skipped_indices = []
        for idx_name in indices.keys():
            if not idx_name.startswith("ragflow_"):
                continue
            suffix = idx_name[len("ragflow_"):]
            if _TENANT_ID_PATTERN.match(suffix):
                tenant_ids.append(suffix)
            else:
                skipped_indices.append(idx_name)
        if skipped_indices:
            _log(f"[ES] Skipped {len(skipped_indices)} non-tenant indices: {skipped_indices}")
        _log(f"[ES] Found {len(tenant_ids)} tenant index(es): {tenant_ids}")
        return tenant_ids
    except Exception as e:
        _log(f"[ES] Failed to list indices: {e}", "ERROR")
        logger.error("list_all_tenant_ids failed", exc_info=True)
        return []


if __name__ == "__main__":
    import argparse
    import os

    _CLI_MODE = True

    # 初始化RAGFlow环境
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

    # 确保 stdout 日志可见（不依赖日志文件）
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)]
    )

    parser = argparse.ArgumentParser(description="Sync ES chunk vectors to Milvus")
    parser.add_argument("--tenant-id", required=False, help="Tenant ID to sync; omit to sync ALL tenants")
    parser.add_argument("--kb-ids", nargs="*", help="Optional list of knowledge base IDs to sync")
    parser.add_argument("--doc-ids", nargs="*", help="Optional list of document IDs to sync")
    parser.add_argument("--batch-size", type=int, default=100, help="Batch size for sync, default 100")
    parser.add_argument("--delay", type=float, default=0.1, help="Delay between batches in seconds, default 0.1")
    parser.add_argument(
        "--ensure-indexes",
        action="store_true",
        help="Only backfill scalar indexes (kb_id/doc_id/tag_kwd) on existing collections, skip data sync"
    )

    args = parser.parse_args()

    _log("=" * 60)
    _log("RAGFlow ES → Milvus Sync Tool")
    _log("=" * 60)

    if args.tenant_id:
        tenant_ids = [args.tenant_id]
        _log(f"[MODE] Single tenant: {args.tenant_id}")
    else:
        _log("[MODE] All tenants (auto-discover from ES)")
        tenant_ids = list_all_tenant_ids()
        if not tenant_ids:
            _log("No ragflow_* indices found in ES, nothing to sync.", "WARNING")
            sys.exit(0)

    # ── 仅补建标量索引模式（不写数据） ─────────────────────────
    if args.ensure_indexes:
        _log(f"[PLAN] Backfill scalar indexes on {len(tenant_ids)} tenant(s)")
        if not settings.milvusConn or not settings.milvusConn.enabled:
            _log("Milvus is not enabled, abort", "ERROR")
            sys.exit(1)
        if hasattr(settings.milvusConn, "_ensure_connected") and not settings.milvusConn._ensure_connected():
            _log(f"Milvus enabled but not reachable ({settings.milvusConn.host}:{settings.milvusConn.port}), abort", "ERROR")
            sys.exit(1)

        total_built = 0
        for i, tid in enumerate(tenant_ids, 1):
            _log(f"\n[TENANT {i}/{len(tenant_ids)}] {tid}")
            built = settings.milvusConn.ensure_scalar_indexes(tid) or {}
            for col, fields in built.items():
                _log(f"  [INDEX] {col}: created {fields}")
                total_built += len(fields)
            if not built:
                _log(f"  [INDEX] tenant={tid}: no new indexes (already present or no collections)")

        _log(f"\n[DONE] backfill complete, total new indexes: {total_built}")
        sys.exit(0)

    _log(f"[PLAN] Will sync {len(tenant_ids)} tenant(s), batch_size={args.batch_size}, delay={args.delay}s")

    total_all = success_all = failed_all = 0
    skipped_all = skipped_kg_all = skipped_empty_all = skipped_other_all = 0
    for i, tid in enumerate(tenant_ids, 1):
        _log(f"\n{'='*40}")
        _log(f"[TENANT {i}/{len(tenant_ids)}] {tid}")
        _log(f"{'='*40}")
        result = sync_chunks_to_milvus(
            tenant_id=tid,
            kb_ids=args.kb_ids,
            doc_ids=args.doc_ids,
            batch_size=args.batch_size,
            delay=args.delay
        )
        total_all += result["total"]
        success_all += result["success"]
        failed_all += result["failed"]
        skipped_all += result.get("skipped", 0)
        br = result.get("skipped_breakdown") or {}
        skipped_kg_all += br.get("kg", 0)
        skipped_empty_all += br.get("empty", 0)
        skipped_other_all += br.get("other", 0)

    _log(f"\n{'='*60}")
    _log("OVERALL SYNC RESULT")
    _log(f"{'='*60}")
    _log(f"Tenants synced : {len(tenant_ids)}")
    _log(f"Total chunks   : {total_all}")
    _log(f"Success        : {success_all}")
    _log(f"Skipped        : {skipped_all} (kg={skipped_kg_all}, "
         f"empty={skipped_empty_all}, other={skipped_other_all})")
    _log(f"Failed         : {failed_all}")
    _log(f"{'='*60}")

    sys.exit(1 if failed_all > 0 else 0)
