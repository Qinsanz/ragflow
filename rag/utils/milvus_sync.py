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
import time
from typing import List, Optional
from elasticsearch import ElasticsearchException
from common import settings
from rag.nlp import search

logger = logging.getLogger(__name__)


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
        同步结果统计：{total, success, failed, duration}
    """
    if not settings.milvusConn or not settings.milvusConn.enabled:
        logger.error("Milvus is not enabled, sync aborted")
        return {"total": 0, "success": 0, "failed": 0, "duration": 0}

    if not hasattr(settings.docStoreConn, "es"):
        logger.error("milvus_sync only supports Elasticsearch as the primary doc store (DOC_ENGINE=elasticsearch). "
                     "Current doc engine does not have an ES backend, sync aborted.")
        return {"total": 0, "success": 0, "failed": 0, "duration": 0}

    start_time = time.time()
    total = 0
    success = 0
    failed = 0

    # 构建ES查询条件
    es_index = search.index_name(tenant_id)
    if not settings.docStoreConn.index_exist(es_index, ""):
        logger.error(f"ES index {es_index} not exists, sync aborted")
        return {"total": 0, "success": 0, "failed": 0, "duration": 0}

    query_filters = []
    if kb_ids:
        query_filters.append({"terms": {"kb_id": kb_ids}})
    if doc_ids:
        query_filters.append({"terms": {"doc_id": doc_ids}})

    es_query = {
        "query": {"bool": {"filter": query_filters}} if query_filters else {"match_all": {}},
        "_source": ["kb_id", "doc_id", "tag_kwd", "q_*_vec"]  # 只读取需要的字段，减少传输量
    }

    logger.info(f"Starting sync chunks from ES {es_index} to Milvus, batch_size={batch_size}, delay={delay}s")
    logger.info(f"Sync filter: tenant_id={tenant_id}, kb_ids={kb_ids}, doc_ids={doc_ids}")

    try:
        # 使用scroll分页查询，避免内存溢出
        scroll = settings.docStoreConn.es.search(
            index=es_index,
            body=es_query,
            scroll="5m",
            size=batch_size,
            request_timeout=60
        )
        scroll_id = scroll["_scroll_id"]
        total_hits = scroll["hits"]["total"]["value"] if isinstance(scroll["hits"]["total"], dict) else scroll["hits"]["total"]
        logger.info(f"Total chunks to sync: {total_hits}")

        while scroll["hits"]["hits"]:
            batch = scroll["hits"]["hits"]
            chunk_batch = []

            for hit in batch:
                source = hit["_source"]
                chunk = {
                    "id": hit["_id"],
                    "kb_id": source.get("kb_id", ""),
                    "doc_id": source.get("doc_id", ""),
                    "tag_kwd": source.get("tag_kwd", []),
                }
                # 添加向量字段（自动匹配维度）
                for k, v in source.items():
                    if k.startswith("q_") and k.endswith("_vec"):
                        chunk[k] = v
                chunk_batch.append(chunk)

            # 写入Milvus，复用现有insert逻辑，自动处理建表、错误容错
            try:
                if chunk_batch:
                    settings.milvusConn.insert(tenant_id, chunk_batch)
                    success += len(chunk_batch)
                    total += len(chunk_batch)
                    logger.info(f"Synced {total}/{total_hits} chunks, success={success}, failed={failed}")
            except Exception as e:
                failed += len(chunk_batch)
                logger.error(f"Failed to sync batch of {len(chunk_batch)} chunks: {str(e)}", exc_info=True)

            # 限流延时
            if delay > 0 and len(batch) == batch_size:
                time.sleep(delay)

            # 获取下一页
            try:
                scroll = settings.docStoreConn.es.scroll(scroll_id=scroll_id, scroll="5m")
                scroll_id = scroll["_scroll_id"]
            except ElasticsearchException as e:
                logger.error(f"ES scroll error: {str(e)}", exc_info=True)
                break

        # 清理scroll
        try:
            settings.docStoreConn.es.clear_scroll(scroll_id=scroll_id)
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Sync failed with error: {str(e)}", exc_info=True)

    duration = round(time.time() - start_time, 2)
    logger.info(f"Sync completed! total={total}, success={success}, failed={failed}, duration={duration}s")

    return {
        "total": total,
        "success": success,
        "failed": failed,
        "duration": duration
    }


if __name__ == "__main__":
    import argparse
    import sys
    import os

    # 初始化RAGFlow环境
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from common.log_utils import init_root_logger
    init_root_logger("milvus_sync")

    parser = argparse.ArgumentParser(description="Sync ES chunk vectors to Milvus")
    parser.add_argument("--tenant-id", required=True, help="Tenant ID to sync")
    parser.add_argument("--kb-ids", nargs="*", help="Optional list of knowledge base IDs to sync")
    parser.add_argument("--doc-ids", nargs="*", help="Optional list of document IDs to sync")
    parser.add_argument("--batch-size", type=int, default=100, help="Batch size for sync, default 100")
    parser.add_argument("--delay", type=float, default=0.1, help="Delay between batches in seconds, default 0.1")

    args = parser.parse_args()

    result = sync_chunks_to_milvus(
        tenant_id=args.tenant_id,
        kb_ids=args.kb_ids,
        doc_ids=args.doc_ids,
        batch_size=args.batch_size,
        delay=args.delay
    )

    print(f"\nSync Result:")
    print(f"Total chunks: {result['total']}")
    print(f"Success: {result['success']}")
    print(f"Failed: {result['failed']}")
    print(f"Duration: {result['duration']}s")

    if result["failed"] > 0:
        sys.exit(1)
    sys.exit(0)
