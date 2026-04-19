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
import time

from quart import request
from common.constants import RetCode
from api.apps import login_required, current_user
from api.utils.api_utils import get_json_result, get_request_json
from rag.utils.milvus_sync import sync_chunks_to_milvus, list_all_tenant_ids

logger = logging.getLogger(__name__)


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
            "total": 1000,
            "success": 1000,
            "failed": 0,
            "duration": 12.5
        }
    }
    """
    req = (await get_request_json()) or {}

    all_tenants = req.get("all_tenants", False)
    kb_ids = req.get("kb_ids") or None
    doc_ids = req.get("doc_ids") or None
    batch_size = int(req.get("batch_size", 100))
    delay = float(req.get("delay", 0.1))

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
    else:
        tid = req.get("tenant_id") or current_user.id
        tenant_ids = [tid]
        logger.info(f"[milvus_sync] single tenant mode: {tid}")

    t0 = time.time()
    total_all = success_all = failed_all = 0
    tenant_results = []

    for tid in tenant_ids:
        logger.info(f"[milvus_sync] syncing tenant={tid}, kb_ids={kb_ids}, doc_ids={doc_ids}, "
                    f"batch_size={batch_size}, delay={delay}")
        result = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda _tid=tid: sync_chunks_to_milvus(
                tenant_id=_tid,
                kb_ids=kb_ids,
                doc_ids=doc_ids,
                batch_size=batch_size,
                delay=delay,
            )
        )
        total_all += result["total"]
        success_all += result["success"]
        failed_all += result["failed"]
        tenant_results.append({
            "tenant_id": tid,
            **result,
        })
        logger.info(f"[milvus_sync] tenant={tid} done: {result}")

    overall_duration = round(time.time() - t0, 2)
    logger.info(f"[milvus_sync] overall done: total={total_all}, success={success_all}, "
                f"failed={failed_all}, duration={overall_duration}s")

    data = {
        "tenants": tenant_results,
        "total": total_all,
        "success": success_all,
        "failed": failed_all,
        "duration": overall_duration,
    }

    if failed_all > 0:
        return get_json_result(code=RetCode.SERVER_ERROR, message=f"{failed_all} chunks failed", data=data)

    return get_json_result(data=data)
