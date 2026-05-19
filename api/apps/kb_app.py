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
import copy
import json
import logging
import random
import re

from common.metadata_utils import turn2jsonschema
from quart import request
import numpy as np

from api.db.services.connector_service import Connector2KbService
from api.db.services.llm_service import LLMBundle
from api.db.services.document_service import DocumentService, queue_raptor_o_graphrag_tasks
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.pipeline_operation_log_service import PipelineOperationLogService
from api.db.services.task_service import TaskService, GRAPH_RAPTOR_FAKE_DOC_ID
from api.db.services.user_service import TenantService, UserTenantService
from api.db.joint_services.tenant_model_service import get_model_config_by_type_and_name, get_model_config_by_id
from api.utils.api_utils import (
    get_error_data_result,
    server_error_response,
    get_data_error_result,
    validate_request,
    get_request_json,
)
from common.misc_utils import thread_pool_exec
from api.db import VALID_FILE_TYPES
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.db_models import File
from api.utils.api_utils import get_json_result
from api.utils.tenant_utils import ensure_tenant_model_id_for_params
from rag.nlp import search
from rag.utils.milvus_sync import submit_milvus_tag_sync
from api.constants import DATASET_NAME_LIMIT, MAX_ID_LIST_SIZE
from rag.utils.redis_conn import REDIS_CONN
from common.constants import RetCode, PipelineTaskType, StatusEnum, VALID_TASK_STATUS, FileSource, LLMType, PAGERANK_FLD
from common import settings
from common.doc_store.doc_store_base import OrderByExpr
from api.apps import login_required, current_user

@manager.route('/create', methods=['post'])  # noqa: F821
@login_required
@validate_request("name")
async def create():
    req = await get_request_json()
    create_dict = ensure_tenant_model_id_for_params(current_user.id, req)
    e, res = KnowledgebaseService.create_with_name(
        name = create_dict.pop("name", None),
        tenant_id = current_user.id,
        parser_id = create_dict.pop("parser_id", None),
        **create_dict
    )

    if not e:
        return res

    try:
        if not KnowledgebaseService.save(**res):
            return get_data_error_result()
        return get_json_result(data={"kb_id":res["id"]})
    except Exception as e:
        return server_error_response(e)


@manager.route('/update', methods=['post'])  # noqa: F821
@login_required
@validate_request("kb_id", "name")
async def update():
    req = await get_request_json()
    update_dict = ensure_tenant_model_id_for_params(current_user.id, req)

    # 白名单: 前端 (datasets 页面) 习惯把整条 KB 对象原样回传, 含 doc_num /
    # chunk_num / token_num / create_time / created_by 等只读或审计字段.
    # 静默 drop 非白名单字段, 避免:
    #   1) 聚合统计字段被前端旧值覆盖, 跟实际 ES / chunks 状态不一致
    #   2) 审计字段 (created_by / create_time / update_time) 被篡改
    #   3) 任务状态字段 (graphrag_task_id / raptor_* / mindmap_*) 被误清空
    # 老接口曾用 @not_allowed_parameters 黑名单硬拒, 改名等基础操作误伤面太大.
    _ALLOWED_FIELDS = {
        "kb_id", "name", "avatar", "language", "description",
        "embd_id", "tenant_embd_id",
        "permission", "similarity_threshold", "vector_similarity_weight",
        "parser_id", "parser_config", "pagerank", "tag_id", "pipeline_id",
        "connectors",
    }
    update_dict = {k: v for k, v in update_dict.items() if k in _ALLOWED_FIELDS}

    if not isinstance(update_dict["name"], str):
        return get_data_error_result(message="Dataset name must be string.")
    if update_dict["name"].strip() == "":
        return get_data_error_result(message="Dataset name can't be empty.")
    if len(update_dict["name"].encode("utf-8")) > DATASET_NAME_LIMIT:
        return get_data_error_result(
            message=f"Dataset name length is {len(update_dict['name'])} which is large than {DATASET_NAME_LIMIT}")
    update_dict["name"] = update_dict["name"].strip()
    e, kb = KnowledgebaseService.get_by_id(update_dict["kb_id"])
    if not e:
        return get_data_error_result(
            message="Can't find this dataset!")

    # 抓 update 前 parser_config 快照，update 后跟新值做 diff 自动 sync 到未完成 doc。
    # 解决"改了 KB 的 LLM / chunk 参数但老 doc 仍用旧 snapshot"的体验问题。
    # 用 deepcopy 防御性深拷贝：parser_config 含嵌套 dict (raptor / graphrag),
    # 即使 update_dict 路径上意外原地修改 kb.parser_config 的子 dict, 这里的快照也不会被污染。
    old_parser_config = copy.deepcopy(kb.parser_config or {})

    # 兼容部分更新：未传字段保持旧值，避免重命名时覆盖 tag_id 等信息
    if "parser_id" not in update_dict or update_dict.get("parser_id") is None:
        update_dict["parser_id"] = kb.parser_id
    if "description" not in update_dict or update_dict.get("description") is None:
        update_dict["description"] = kb.description

    if settings.DOC_ENGINE_INFINITY:
        parser_id = update_dict.get("parser_id")
        if isinstance(parser_id, str) and parser_id.lower() == "tag":
            return get_json_result(
                code=RetCode.OPERATING_ERROR,
                message="The chunking method Tag has not been supported by Infinity yet.",
                data=False,
            )
        if "pagerank" in update_dict and update_dict["pagerank"] > 0:
            return get_json_result(
                code=RetCode.DATA_ERROR,
                message="'pagerank' can only be set when doc_engine is elasticsearch",
                data=False,
            )

    if not KnowledgebaseService.accessible4deletion(update_dict["kb_id"], current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )
    try:
        if not KnowledgebaseService.query(
                created_by=current_user.id, id=update_dict["kb_id"]):
            return get_json_result(
                data=False, message='Only owner of dataset authorized for this operation.',
                code=RetCode.OPERATING_ERROR)

        # Rename folder in FileService
        if update_dict["name"].lower() != kb.name.lower():
            FileService.filter_update(
                [
                    File.tenant_id == kb.tenant_id,
                    File.source_type == FileSource.KNOWLEDGEBASE,
                    File.type == "folder",
                    File.name == kb.name,
                ],
                {"name": update_dict["name"]},
            )

        if update_dict["name"].lower() != kb.name.lower() \
                and len(
            KnowledgebaseService.query(name=update_dict["name"], tenant_id=current_user.id, status=StatusEnum.VALID.value)) >= 1:
            return get_data_error_result(
                message="Duplicated dataset name.")

        del update_dict["kb_id"]
        connectors = []
        if "connectors" in update_dict:
            connectors = update_dict["connectors"]
            del update_dict["connectors"]
        if not KnowledgebaseService.update_by_id(kb.id, update_dict):
            return get_data_error_result()

        if kb.pagerank != update_dict.get("pagerank", 0):
            if update_dict.get("pagerank", 0) > 0:
                await thread_pool_exec(
                    settings.docStoreConn.update,
                    {"kb_id": kb.id},
                    {PAGERANK_FLD: update_dict["pagerank"]},
                    search.index_name(kb.tenant_id),
                    kb.id,
                )
            else:
                # Elasticsearch requires PAGERANK_FLD be non-zero!
                await thread_pool_exec(
                    settings.docStoreConn.update,
                    {"exists": PAGERANK_FLD},
                    {"remove": PAGERANK_FLD},
                    search.index_name(kb.tenant_id),
                    kb.id,
                )

        e, kb = KnowledgebaseService.get_by_id(kb.id)
        if not e:
            return get_data_error_result(
                message="Database error (Knowledgebase rename)!")

        # 自动同步 parser_config 变化字段到所有未完成 doc。
        # 仅同步 diff（一级 key 维度）；已 DONE 的 doc 不动；同步失败只 log，不影响 /update 返回。
        try:
            new_parser_config = dict(kb.parser_config or {})
            diff_keys = [
                k for k in set(new_parser_config) | set(old_parser_config)
                if new_parser_config.get(k) != old_parser_config.get(k)
            ]
            if diff_keys:
                sync_result = DocumentService.sync_parser_config_fields_from_kb(
                    kb_id=kb.id, fields=diff_keys, dry_run=False,
                )
                logging.info(
                    f"[kb update auto-sync] kb={kb.id} fields={diff_keys} "
                    f"affected={sync_result.get('affected')} "
                    f"candidate={sync_result.get('candidate')} "
                    f"skipped_completed={sync_result.get('skipped_completed')}"
                )
        except Exception as sync_ex:
            logging.error(f"[kb update auto-sync] kb={kb.id} failed: {sync_ex}", exc_info=True)

        errors = Connector2KbService.link_connectors(kb.id, [conn for conn in connectors], current_user.id)
        if errors:
            logging.error("Link KB errors: ", errors)
        kb = kb.to_dict()
        kb.update(update_dict)
        kb["connectors"] = connectors

        return get_json_result(data=kb)
    except Exception as e:
        return server_error_response(e)


@manager.route('/sync_parser_config_to_docs', methods=['post'])  # noqa: F821
@login_required
@validate_request("kb_id")
async def sync_parser_config_to_docs():
    """Propagate selected KB.parser_config fields to all not-yet-completed docs.

    Body:
        kb_id: required.
        fields: optional list of parser_config keys to sync. Defaults to ["llm_id"].
        dry_run: optional bool, when true return counts without writing.

    Only docs with run != DONE are affected; DONE docs are skipped.
    """
    req = await get_request_json()
    kb_id = req["kb_id"]
    fields = req.get("fields") or ["llm_id"]
    dry_run = bool(req.get("dry_run", False))

    e, kb = KnowledgebaseService.get_by_id(kb_id)
    if not e:
        return get_data_error_result(message="Can't find this dataset!")

    if not KnowledgebaseService.accessible4deletion(kb_id, current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR,
        )

    try:
        result = DocumentService.sync_parser_config_fields_from_kb(
            kb_id=kb_id, fields=fields, dry_run=dry_run,
        )
        return get_json_result(data=result)
    except Exception as ex:
        return server_error_response(ex)


@manager.route('/update_metadata_setting', methods=['post'])  # noqa: F821
@login_required
@validate_request("kb_id", "metadata")
async def update_metadata_setting():
    req = await get_request_json()
    e, kb = KnowledgebaseService.get_by_id(req["kb_id"])
    if not e:
        return get_data_error_result(
            message="Database error (Knowledgebase rename)!")
    kb = kb.to_dict()
    kb["parser_config"]["metadata"] = req["metadata"]
    kb["parser_config"]["enable_metadata"] = req.get("enable_metadata", True)
    KnowledgebaseService.update_by_id(kb["id"], kb)
    return get_json_result(data=kb)


@manager.route('/detail', methods=['GET'])  # noqa: F821
@login_required
def detail():
    kb_id = request.args["kb_id"]
    try:
        tenants = UserTenantService.query(user_id=current_user.id)
        for tenant in tenants:
            if KnowledgebaseService.query(
                    tenant_id=tenant.tenant_id, id=kb_id):
                break
        else:
            return get_json_result(
                data=False, message='Only owner of dataset authorized for this operation.',
                code=RetCode.OPERATING_ERROR)
        kb = KnowledgebaseService.get_detail(kb_id)
        if not kb:
            return get_data_error_result(
                message="Can't find this dataset!")
        kb["size"] = DocumentService.get_total_size_by_kb_id(kb_id=kb["id"],keywords="", run_status=[], types=[])
        kb["connectors"] = Connector2KbService.list_connectors(kb_id)
        if kb["parser_config"].get("metadata"):
            kb["parser_config"]["metadata"] = turn2jsonschema(kb["parser_config"]["metadata"])

        for key in ["graphrag_task_finish_at", "raptor_task_finish_at", "mindmap_task_finish_at"]:
            if finish_at := kb.get(key):
                kb[key] = finish_at.strftime("%Y-%m-%d %H:%M:%S")
        return get_json_result(data=kb)
    except Exception as e:
        return server_error_response(e)


@manager.route('/list', methods=['POST'])  # noqa: F821
@login_required
async def list_kbs():
    req = await get_request_json()
    args = request.args

    # Body first, query string fallback (same behavior as Go kb/list handler).
    keywords = req.get("keywords", args.get("keywords", ""))
    page_number = int(req.get("page", args.get("page", 0)) or 0)
    items_per_page = int(req.get("page_size", args.get("page_size", 0)) or 0)
    parser_id = req.get("parser_id", args.get("parser_id"))
    orderby = req.get("orderby", args.get("orderby", "create_time"))

    desc_raw = req.get("desc", args.get("desc", "true"))
    if isinstance(desc_raw, bool):
        desc = desc_raw
    else:
        desc = str(desc_raw).lower() != "false"

    tag_ids = req.get("tag_ids", [])
    if isinstance(tag_ids, str):
        tag_ids = [tag_id.strip() for tag_id in tag_ids.split(",") if tag_id.strip()]
    elif isinstance(tag_ids, list):
        tag_ids = [str(tag_id).strip() for tag_id in tag_ids if str(tag_id).strip()]
    else:
        tag_ids = []

    # ids 支持 list[str] 或 "id1,id2,id3" 字符串,供 Java 侧批量按 KB id 拉取
    ids = req.get("ids", args.get("ids", []))
    if isinstance(ids, str):
        ids = [s.strip() for s in ids.split(",") if s.strip()]
    elif isinstance(ids, list):
        ids = [str(s).strip() for s in ids if s is not None and str(s).strip()]
    else:
        ids = []
    if len(ids) > MAX_ID_LIST_SIZE:
        return get_data_error_result(
            message=f"`ids` size must be <= {MAX_ID_LIST_SIZE} (got {len(ids)})"
        )

    owner_ids = req.get("owner_ids", [])

    # 外部创建人多选 IN 过滤（display-only 字段，不影响权限链路）。
    # 同时支持 list[str] / "id1,id2" 字符串两种形态,方便 Java caller。
    def _parse_str_list(raw):
        if isinstance(raw, str):
            return [s.strip() for s in raw.split(",") if s.strip()]
        if isinstance(raw, list):
            return [str(s).strip() for s in raw if s is not None and str(s).strip()]
        return []
    create_by = _parse_str_list(req.get("create_by", args.get("create_by")))
    create_by_name = _parse_str_list(req.get("create_by_name", args.get("create_by_name")))

    try:
        # 标签筛选场景按业务要求返回全部匹配项，不受分页参数影响
        ignore_pagination = len(tag_ids) > 0
        query_page = 0 if ignore_pagination else page_number
        query_page_size = 0 if ignore_pagination else items_per_page

        if not owner_ids:
            tenants = TenantService.get_joined_tenants_by_user_id(current_user.id)
            tenants = [m["tenant_id"] for m in tenants]
            kbs, total = KnowledgebaseService.get_by_tenant_ids(
                tenants, current_user.id, query_page,
                query_page_size, orderby, desc, keywords, parser_id, tag_ids,
                ids=ids,
                create_by=create_by or None,
                create_by_name=create_by_name or None)
        else:
            tenants = owner_ids
            kbs, total = KnowledgebaseService.get_by_tenant_ids(
                tenants, current_user.id, 0,
                0, orderby, desc, keywords, parser_id, tag_ids,
                ids=ids,
                create_by=create_by or None,
                create_by_name=create_by_name or None)
            kbs = [kb for kb in kbs if kb["tenant_id"] in tenants]
            total = len(kbs)
            if not ignore_pagination and page_number and items_per_page:
                kbs = kbs[(page_number-1)*items_per_page:page_number*items_per_page]
        return get_json_result(data={"kbs": kbs, "total": total})
    except Exception as e:
        return server_error_response(e)


@manager.route('/bulk_update_creator', methods=['post'])  # noqa: F821
@login_required
@validate_request("kb_ids")
async def bulk_update_creator():
    """批量更新 KB 的 create_by / create_by_name (display-only,不影响检索/权限链路)。

    Body:
        kb_ids: 必填,list[str], 长度 ≤ MAX_ID_LIST_SIZE
        create_by: 可选, 字符串(≤ 64 字符)或 null
                   - 不传该 key = 不动该字段
                   - 传 null / "" = 清空字段
        create_by_name: 可选, 字符串(≤ 128 字符)或 null, 语义同上
        至少 create_by / create_by_name 中传一个, 否则返回 400。

    **权限**: 已绕过 owner 校验 — 任何已登录用户都能改**任何 KB**(包括跨 tenant)
    的这两个字段。仅限受控场景使用 (Java caller 批量回填外部创建人元数据)。
    每次成功更新都会留 INFO log 用于审计追溯。

    返回: {
      "updated": N,                  # 成功改动数
      "skipped_unauth": 0,           # 永久为 0 (已绕过权限), 字段保留兼容前端
      "skipped_not_found": K,        # KB 不存在数
      "failed_ids": [...],           # update_by_id 异常 / 返回 False 的 kb_id 列表
    }
    """
    # MySQL 列宽上限 — 跟 Knowledgebase 模型 CharField(max_length=...) 严格对齐。
    # 超长输入提前 400, 避免 peewee/MySQL 抛 ER_DATA_TOO_LONG(1406) 让接口返回 500。
    CREATE_BY_MAX = 64
    CREATE_BY_NAME_MAX = 128

    req = await get_request_json()
    kb_ids = req.get("kb_ids") or []
    if not isinstance(kb_ids, list) or not kb_ids:
        return get_data_error_result(message="kb_ids must be a non-empty list.")
    if len(kb_ids) > MAX_ID_LIST_SIZE:
        return get_data_error_result(
            message=f"`kb_ids` size must be <= {MAX_ID_LIST_SIZE} (got {len(kb_ids)})"
        )

    # 字段级 "未传则不动" 语义:用 sentinel 区分 "未传" / "显式 null/空字符串清空"
    _SENTINEL = object()
    new_create_by = req.get("create_by", _SENTINEL)
    new_create_by_name = req.get("create_by_name", _SENTINEL)
    if new_create_by is _SENTINEL and new_create_by_name is _SENTINEL:
        return get_data_error_result(
            message="At least one of 'create_by' / 'create_by_name' must be provided."
        )

    # 归一化:null → ""(清空); 字符串去前后空格;非字符串报错
    def _norm(v):
        if v is None:
            return ""
        if isinstance(v, str):
            return v.strip()
        return None  # 非法

    if new_create_by is not _SENTINEL:
        new_create_by = _norm(new_create_by)
        if new_create_by is None:
            return get_data_error_result(message="create_by must be string or null.")
        if len(new_create_by) > CREATE_BY_MAX:
            return get_data_error_result(
                message=f"create_by too long (max {CREATE_BY_MAX} chars, got {len(new_create_by)})."
            )
    if new_create_by_name is not _SENTINEL:
        new_create_by_name = _norm(new_create_by_name)
        if new_create_by_name is None:
            return get_data_error_result(message="create_by_name must be string or null.")
        if len(new_create_by_name) > CREATE_BY_NAME_MAX:
            return get_data_error_result(
                message=f"create_by_name too long (max {CREATE_BY_NAME_MAX} chars, got {len(new_create_by_name)})."
            )

    # **绕过 owner 权限检查**: 任何已登录用户都能改任何 KB 的 create_by / create_by_name,
    # 包括跨 tenant。理由: 这两个字段是 display-only 外部创建人元数据
    # (Java caller 批量回填用), 不进任何权限 / 检索 / 团队访问链路, 最坏影响是
    # "显示的创建人"被改, 不会泄露数据 / 篡改 KB 内容。
    # 业务约束: 接口体只允许 create_by / create_by_name 两个 key, 其他 KB 字段
    # 完全不动 (上面 _SENTINEL 解析逻辑就保证了 patch 只含这两个 key)。
    # 安全兜底: 每次成功 update 都 INFO log 一行(who 改了 what), 跨 tenant 修改可追溯。
    updated, skipped_unauth, skipped_not_found, failed_ids = 0, 0, 0, []
    for kb_id in kb_ids:
        try:
            ok, kb = KnowledgebaseService.get_by_id(kb_id)
            if not ok:
                skipped_not_found += 1
                continue

            patch = {}
            if new_create_by is not _SENTINEL:
                patch["create_by"] = new_create_by
            if new_create_by_name is not _SENTINEL:
                patch["create_by_name"] = new_create_by_name
            if not KnowledgebaseService.update_by_id(kb_id, patch):
                failed_ids.append(kb_id)
                continue
            updated += 1
            # 审计日志: 由于绕过 owner 校验, 跨用户/跨 tenant 改动需可追溯。
            # 字段值原值 (kb.create_by / kb.create_by_name) 也打出来方便回滚。
            logging.info(
                f"[bulk_update_creator] user={current_user.id} kb={kb_id} "
                f"tenant_owner={getattr(kb, 'created_by', '?')} "
                f"create_by: {getattr(kb, 'create_by', None)!r} -> "
                f"{patch.get('create_by', '<unchanged>')!r} | "
                f"create_by_name: {getattr(kb, 'create_by_name', None)!r} -> "
                f"{patch.get('create_by_name', '<unchanged>')!r}"
            )
        except Exception as e:
            logging.error(f"[bulk_update_creator] kb={kb_id} failed: {e}", exc_info=True)
            failed_ids.append(kb_id)

    return get_json_result(data={
        "updated": updated,
        # skipped_unauth 永远为 0 (已绕过 owner 检查), 字段保留兼容前端 UI 显示
        "skipped_unauth": skipped_unauth,
        "skipped_not_found": skipped_not_found,
        "failed_ids": failed_ids,
    })


@manager.route('/rm', methods=['post'])  # noqa: F821
@login_required
@validate_request("kb_id")
async def rm():
    req = await get_request_json()
    uid = current_user.id
    if not KnowledgebaseService.accessible4deletion(req["kb_id"], uid):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )
    try:
        kbs = KnowledgebaseService.query(
            created_by=uid, id=req["kb_id"])
        if not kbs:
            return get_json_result(
                data=False, message='Only owner of dataset authorized for this operation.',
                code=RetCode.OPERATING_ERROR)

        def _rm_sync():
            for doc in DocumentService.query(kb_id=req["kb_id"]):
                if not DocumentService.remove_document(doc, kbs[0].tenant_id):
                    return get_data_error_result(
                        message="Database error (Document removal)!")
                f2d = File2DocumentService.get_by_document_id(doc.id)
                if f2d:
                    FileService.filter_delete([File.source_type == FileSource.KNOWLEDGEBASE, File.id == f2d[0].file_id])
                File2DocumentService.delete_by_document_id(doc.id)
            FileService.filter_delete(
                [
                    File.tenant_id == kbs[0].tenant_id,
                    File.source_type == FileSource.KNOWLEDGEBASE,
                    File.type == "folder",
                    File.name == kbs[0].name,
                ]
            )
            # Delete the table BEFORE deleting the database record
            for kb in kbs:
                try:
                    settings.docStoreConn.delete({"kb_id": kb.id}, search.index_name(kb.tenant_id), kb.id)
                    settings.docStoreConn.delete_idx(search.index_name(kb.tenant_id), kb.id)
                    logging.info(f"Dropped index for dataset {kb.id}")

                    # Delete from Milvus if enabled
                    if settings.milvusConn and settings.milvusConn.enabled:
                        try:
                            settings.milvusConn.delete_by_kb_id(kb.tenant_id, kb.id)
                            logging.info(f"Deleted dataset {kb.id} from Milvus")
                        except Exception as e:
                            logging.warning(f"Failed to delete dataset from Milvus: {e}", exc_info=True)
                except Exception as e:
                    logging.error(f"Failed to drop index for dataset {kb.id}: {e}")

            if not KnowledgebaseService.delete_by_id(req["kb_id"]):
                return get_data_error_result(
                    message="Database error (Knowledgebase removal)!")
            for kb in kbs:
                if hasattr(settings.STORAGE_IMPL, 'remove_bucket'):
                    settings.STORAGE_IMPL.remove_bucket(kb.id)
            return get_json_result(data=True)

        return await thread_pool_exec(_rm_sync)
    except Exception as e:
        return server_error_response(e)


# qh-fork: field 兼容映射。前端可能传 ES chunk 字段名 (tag_kwd/customer_tag_kwd) 或
# MySQL 列名 (tags/customer_tags)。统一归一化到 MySQL 列名,因为下面 aggregate_tags_by_kb_id
# 走 MySQL,不依赖 ES chunk 是否同步。
_TAG_FIELD_MAP = {
    "tag_kwd": "tags",
    "customer_tag_kwd": "customer_tags",
    "tags": "tags",
    "customer_tags": "customer_tags",
}


@manager.route('/<kb_id>/tags', methods=['GET'])  # noqa: F821
@login_required
def list_tags(kb_id):
    """List aggregated tags for a single KB.

    Query params:
        field (optional): 'tag_kwd' | 'tags' (default) | 'customer_tag_kwd' | 'customer_tags'

    qh-fork: 改走 MySQL document.tags / customer_tags 聚合, 不再走 ES chunk_kwd。
    原因: ES 聚合只看到"已解析 + 同步过 chunk_kwd"的 doc, 未解析 doc 的 tag (MySQL 里有)
    被漏掉, 上传/编辑弹窗的下拉看到的标签不全。MySQL 是 tag 的权威源, 直接聚合保正确。
    """
    if not KnowledgebaseService.accessible(kb_id, current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )

    raw_field = request.args.get("field", "tags")
    mysql_field = _TAG_FIELD_MAP.get(raw_field, "tags")
    tags = DocumentService.aggregate_tags_by_kb_id(kb_id, field=mysql_field)
    return get_json_result(data=tags)


@manager.route('/tags', methods=['GET'])  # noqa: F821
@login_required
def list_tags_from_kbs():
    """List aggregated tags across multiple KBs.

    Query params:
        kb_ids: comma-separated kb id list
        field (optional): 'tag_kwd' | 'tags' (default) | 'customer_tag_kwd' | 'customer_tags'

    qh-fork: 同 list_tags, 改走 MySQL 聚合。多 KB 时把每个 KB 的 [(tag, count), ...] 合并:
    同一 tag 在不同 KB 出现就累加 count。
    """
    kb_ids = [k for k in request.args.get("kb_ids", "").split(",") if k]
    for kb_id in kb_ids:
        if not KnowledgebaseService.accessible(kb_id, current_user.id):
            return get_json_result(
                data=False,
                message='No authorization.',
                code=RetCode.AUTHENTICATION_ERROR
            )

    raw_field = request.args.get("field", "tags")
    mysql_field = _TAG_FIELD_MAP.get(raw_field, "tags")
    merged = {}
    for kb_id in kb_ids:
        for tag, cnt in DocumentService.aggregate_tags_by_kb_id(kb_id, field=mysql_field):
            merged[tag] = merged.get(tag, 0) + cnt
    tags = sorted(merged.items(), key=lambda x: (-x[1], x[0]))
    return get_json_result(data=tags)


@manager.route('/<kb_id>/rm_tags', methods=['POST'])  # noqa: F821
@login_required
async def rm_tags(kb_id):
    req = await get_request_json()
    if not KnowledgebaseService.accessible(kb_id, current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )
    e, kb = KnowledgebaseService.get_by_id(kb_id)

    es_any_updated = False
    for t in req["tags"]:
        try:
            settings.docStoreConn.update({"tag_kwd": t, "kb_id": [kb_id]},
                                         {"remove": {"tag_kwd": t}},
                                         search.index_name(kb.tenant_id),
                                         kb_id)
            es_any_updated = True
        except Exception as e:
            logging.error(f"rm_tags: ES update_by_query failed for tag={t}, kb={kb_id}: {e}")

    # ES 更新成功后异步提交 Milvus 同步（整 KB 范围 —— rm_tags 影响哪些 doc 不预先知道）
    # 后台跑，不阻塞响应；大 KB 上 sync 可能慢（全量 scroll + flush）但用户不会卡
    if es_any_updated:
        submit_milvus_tag_sync(kb.tenant_id, kb_id)

    return get_json_result(data=True)


@manager.route('/<kb_id>/rename_tag', methods=['POST'])  # noqa: F821
@login_required
async def rename_tags(kb_id):
    req = await get_request_json()
    if not KnowledgebaseService.accessible(kb_id, current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )
    e, kb = KnowledgebaseService.get_by_id(kb_id)

    es_updated = False
    try:
        settings.docStoreConn.update({"tag_kwd": req["from_tag"], "kb_id": [kb_id]},
                                         {"remove": {"tag_kwd": req["from_tag"].strip()}, "add": {"tag_kwd": req["to_tag"]}},
                                         search.index_name(kb.tenant_id),
                                         kb_id)
        es_updated = True
    except Exception as e:
        logging.error(f"rename_tags: ES update_by_query failed for {req.get('from_tag')}→{req.get('to_tag')}, kb={kb_id}: {e}")

    if es_updated:
        submit_milvus_tag_sync(kb.tenant_id, kb_id)

    return get_json_result(data=True)


@manager.route('/<kb_id>/knowledge_graph', methods=['GET'])  # noqa: F821
@login_required
async def knowledge_graph(kb_id):
    """获取知识图谱，支持 tags 和 doc_ids 筛选

    筛选层级:
    - kb_id: 必传 (路径参数)
    - tags: 可选，tags 标签列表
    - doc_ids: 可选，文档 ID 列表
    - tags 和 doc_ids 可以不传、传任意一个、或都传
    """
    if not KnowledgebaseService.accessible(kb_id, current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )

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

    obj = {"graph": {}, "mind_map": {}}
    if not settings.docStoreConn.index_exist(search.index_name(kb.tenant_id), kb_id):
        return get_json_result(data=obj)

    sres = await settings.retriever.search(req, search.index_name(kb.tenant_id), [kb_id])
    if not len(sres.ids):
        return get_json_result(data=obj)

    for id in sres.ids[:1]:
        ty = sres.field[id]["knowledge_graph_kwd"]
        try:
            content_json = json.loads(sres.field[id]["content_with_weight"])
        except Exception:
            continue

        obj[ty] = content_json

    if "nodes" in obj["graph"]:
        obj["graph"]["nodes"] = sorted(obj["graph"]["nodes"], key=lambda x: x.get("pagerank", 0), reverse=True)[:256]
        if "edges" in obj["graph"]:
            node_id_set = { o["id"] for o in obj["graph"]["nodes"] }
            filtered_edges = [o for o in obj["graph"]["edges"] if o["source"] != o["target"] and o["source"] in node_id_set and o["target"] in node_id_set]
            obj["graph"]["edges"] = sorted(filtered_edges, key=lambda x: x.get("weight", 0), reverse=True)[:128]
    return get_json_result(data=obj)


@manager.route('/<kb_id>/knowledge_graph', methods=['DELETE'])  # noqa: F821
@login_required
def delete_knowledge_graph(kb_id):
    if not KnowledgebaseService.accessible(kb_id, current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )
    _, kb = KnowledgebaseService.get_by_id(kb_id)
    settings.docStoreConn.delete({"knowledge_graph_kwd": ["graph", "subgraph", "entity", "relation"]}, search.index_name(kb.tenant_id), kb_id)

    return get_json_result(data=True)


@manager.route("/get_meta", methods=["GET"])  # noqa: F821
@login_required
def get_meta():
    kb_ids = request.args.get("kb_ids", "").split(",")
    for kb_id in kb_ids:
        if not KnowledgebaseService.accessible(kb_id, current_user.id):
            return get_json_result(
                data=False,
                message='No authorization.',
                code=RetCode.AUTHENTICATION_ERROR
            )
    return get_json_result(data=DocMetadataService.get_flatted_meta_by_kbs(kb_ids))


@manager.route("/basic_info", methods=["GET"])  # noqa: F821
@login_required
def get_basic_info():
    kb_id = request.args.get("kb_id", "")
    if not KnowledgebaseService.accessible(kb_id, current_user.id):
        return get_json_result(
            data=False,
            message='No authorization.',
            code=RetCode.AUTHENTICATION_ERROR
        )

    basic_info = DocumentService.knowledgebase_basic_info(kb_id)

    return get_json_result(data=basic_info)


@manager.route("/list_pipeline_logs", methods=["POST"])  # noqa: F821
@login_required
async def list_pipeline_logs():
    kb_id = request.args.get("kb_id")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)

    keywords = request.args.get("keywords", "")

    page_number = int(request.args.get("page", 0))
    items_per_page = int(request.args.get("page_size", 0))
    orderby = request.args.get("orderby", "create_time")
    if request.args.get("desc", "true").lower() == "false":
        desc = False
    else:
        desc = True
    create_date_from = request.args.get("create_date_from", "")
    create_date_to = request.args.get("create_date_to", "")
    if create_date_to > create_date_from:
        return get_data_error_result(message="Create data filter is abnormal.")

    req = await get_request_json()

    operation_status = req.get("operation_status", [])
    if operation_status:
        invalid_status = {s for s in operation_status if s not in VALID_TASK_STATUS}
        if invalid_status:
            return get_data_error_result(message=f"Invalid filter operation_status status conditions: {', '.join(invalid_status)}")

    types = req.get("types", [])
    if types:
        invalid_types = {t for t in types if t not in VALID_FILE_TYPES}
        if invalid_types:
            return get_data_error_result(message=f"Invalid filter conditions: {', '.join(invalid_types)} type{'s' if len(invalid_types) > 1 else ''}")

    suffix = req.get("suffix", [])

    try:
        logs, tol = PipelineOperationLogService.get_file_logs_by_kb_id(kb_id, page_number, items_per_page, orderby, desc, keywords, operation_status, types, suffix, create_date_from, create_date_to)
        return get_json_result(data={"total": tol, "logs": logs})
    except Exception as e:
        return server_error_response(e)


@manager.route("/list_pipeline_dataset_logs", methods=["POST"])  # noqa: F821
@login_required
async def list_pipeline_dataset_logs():
    kb_id = request.args.get("kb_id")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)

    page_number = int(request.args.get("page", 0))
    items_per_page = int(request.args.get("page_size", 0))
    orderby = request.args.get("orderby", "create_time")
    if request.args.get("desc", "true").lower() == "false":
        desc = False
    else:
        desc = True
    create_date_from = request.args.get("create_date_from", "")
    create_date_to = request.args.get("create_date_to", "")
    if create_date_to > create_date_from:
        return get_data_error_result(message="Create data filter is abnormal.")

    req = await get_request_json()

    operation_status = req.get("operation_status", [])
    if operation_status:
        invalid_status = {s for s in operation_status if s not in VALID_TASK_STATUS}
        if invalid_status:
            return get_data_error_result(message=f"Invalid filter operation_status status conditions: {', '.join(invalid_status)}")

    try:
        logs, tol = PipelineOperationLogService.get_dataset_logs_by_kb_id(kb_id, page_number, items_per_page, orderby, desc, operation_status, create_date_from, create_date_to)
        return get_json_result(data={"total": tol, "logs": logs})
    except Exception as e:
        return server_error_response(e)


@manager.route("/delete_pipeline_logs", methods=["POST"])  # noqa: F821
@login_required
async def delete_pipeline_logs():
    kb_id = request.args.get("kb_id")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)

    req = await get_request_json()
    log_ids = req.get("log_ids", [])

    PipelineOperationLogService.delete_by_ids(log_ids)

    return get_json_result(data=True)


@manager.route("/pipeline_log_detail", methods=["GET"])  # noqa: F821
@login_required
def pipeline_log_detail():
    log_id = request.args.get("log_id")
    if not log_id:
        return get_json_result(data=False, message='Lack of "Pipeline log ID"', code=RetCode.ARGUMENT_ERROR)

    ok, log = PipelineOperationLogService.get_by_id(log_id)
    if not ok:
        return get_data_error_result(message="Invalid pipeline log ID")

    return get_json_result(data=log.to_dict())


@manager.route("/run_graphrag", methods=["POST"])  # noqa: F821
@login_required
async def run_graphrag():
    req = await get_request_json()

    kb_id = req.get("kb_id", "")
    if not kb_id:
        return get_error_data_result(message='Lack of "KB ID"')

    ok, kb = KnowledgebaseService.get_by_id(kb_id)
    if not ok:
        return get_error_data_result(message="Invalid Knowledgebase ID")

    task_id = kb.graphrag_task_id
    if task_id:
        ok, task = TaskService.get_by_id(task_id)
        if not ok:
            logging.warning(f"A valid GraphRAG task id is expected for kb {kb_id}")

        if task and task.progress not in [-1, 1]:
            return get_error_data_result(message=f"Task {task_id} in progress with status {task.progress}. A Graph Task is already running.")

    documents, _ = DocumentService.get_by_kb_id(
        kb_id=kb_id,
        page_number=0,
        items_per_page=0,
        orderby="create_time",
        desc=False,
        keywords="",
        run_status=[],
        types=[],
        suffix=[],
    )
    if not documents:
        return get_error_data_result(message=f"No documents in Knowledgebase {kb_id}")

    sample_document = documents[0]
    document_ids = [document["id"] for document in documents]

    task_id = queue_raptor_o_graphrag_tasks(sample_doc_id=sample_document, ty="graphrag", priority=0, fake_doc_id=GRAPH_RAPTOR_FAKE_DOC_ID, doc_ids=list(document_ids))

    if not KnowledgebaseService.update_by_id(kb.id, {"graphrag_task_id": task_id}):
        logging.warning(f"Cannot save graphrag_task_id for kb {kb_id}")

    return get_json_result(data={"graphrag_task_id": task_id})


@manager.route("/trace_graphrag", methods=["GET"])  # noqa: F821
@login_required
def trace_graphrag():
    kb_id = request.args.get("kb_id", "")
    if not kb_id:
        return get_error_data_result(message='Lack of "KB ID"')

    ok, kb = KnowledgebaseService.get_by_id(kb_id)
    if not ok:
        return get_error_data_result(message="Invalid Knowledgebase ID")

    task_id = kb.graphrag_task_id
    if not task_id:
        return get_json_result(data={})

    ok, task = TaskService.get_by_id(task_id)
    if not ok:
        return get_json_result(data={})

    return get_json_result(data=task.to_dict())


@manager.route("/run_raptor", methods=["POST"])  # noqa: F821
@login_required
async def run_raptor():
    req = await get_request_json()

    kb_id = req.get("kb_id", "")
    if not kb_id:
        return get_error_data_result(message='Lack of "KB ID"')

    ok, kb = KnowledgebaseService.get_by_id(kb_id)
    if not ok:
        return get_error_data_result(message="Invalid Knowledgebase ID")

    task_id = kb.raptor_task_id
    if task_id:
        ok, task = TaskService.get_by_id(task_id)
        if not ok:
            logging.warning(f"A valid RAPTOR task id is expected for kb {kb_id}")

        if task and task.progress not in [-1, 1]:
            return get_error_data_result(message=f"Task {task_id} in progress with status {task.progress}. A RAPTOR Task is already running.")

    documents, _ = DocumentService.get_by_kb_id(
        kb_id=kb_id,
        page_number=0,
        items_per_page=0,
        orderby="create_time",
        desc=False,
        keywords="",
        run_status=[],
        types=[],
        suffix=[],
    )
    if not documents:
        return get_error_data_result(message=f"No documents in Knowledgebase {kb_id}")

    sample_document = documents[0]
    document_ids = [document["id"] for document in documents]

    task_id = queue_raptor_o_graphrag_tasks(sample_doc_id=sample_document, ty="raptor", priority=0, fake_doc_id=GRAPH_RAPTOR_FAKE_DOC_ID, doc_ids=list(document_ids))

    if not KnowledgebaseService.update_by_id(kb.id, {"raptor_task_id": task_id}):
        logging.warning(f"Cannot save raptor_task_id for kb {kb_id}")

    return get_json_result(data={"raptor_task_id": task_id})


@manager.route("/trace_raptor", methods=["GET"])  # noqa: F821
@login_required
def trace_raptor():
    kb_id = request.args.get("kb_id", "")
    if not kb_id:
        return get_error_data_result(message='Lack of "KB ID"')

    ok, kb = KnowledgebaseService.get_by_id(kb_id)
    if not ok:
        return get_error_data_result(message="Invalid Knowledgebase ID")

    task_id = kb.raptor_task_id
    if not task_id:
        return get_json_result(data={})

    ok, task = TaskService.get_by_id(task_id)
    if not ok:
        return get_error_data_result(message="RAPTOR Task Not Found or Error Occurred")

    return get_json_result(data=task.to_dict())


@manager.route("/run_mindmap", methods=["POST"])  # noqa: F821
@login_required
async def run_mindmap():
    req = await get_request_json()

    kb_id = req.get("kb_id", "")
    if not kb_id:
        return get_error_data_result(message='Lack of "KB ID"')

    ok, kb = KnowledgebaseService.get_by_id(kb_id)
    if not ok:
        return get_error_data_result(message="Invalid Knowledgebase ID")

    task_id = kb.mindmap_task_id
    if task_id:
        ok, task = TaskService.get_by_id(task_id)
        if not ok:
            logging.warning(f"A valid Mindmap task id is expected for kb {kb_id}")

        if task and task.progress not in [-1, 1]:
            return get_error_data_result(message=f"Task {task_id} in progress with status {task.progress}. A Mindmap Task is already running.")

    documents, _ = DocumentService.get_by_kb_id(
        kb_id=kb_id,
        page_number=0,
        items_per_page=0,
        orderby="create_time",
        desc=False,
        keywords="",
        run_status=[],
        types=[],
        suffix=[],
    )
    if not documents:
        return get_error_data_result(message=f"No documents in Knowledgebase {kb_id}")

    sample_document = documents[0]
    document_ids = [document["id"] for document in documents]

    task_id = queue_raptor_o_graphrag_tasks(sample_doc_id=sample_document, ty="mindmap", priority=0, fake_doc_id=GRAPH_RAPTOR_FAKE_DOC_ID, doc_ids=list(document_ids))

    if not KnowledgebaseService.update_by_id(kb.id, {"mindmap_task_id": task_id}):
        logging.warning(f"Cannot save mindmap_task_id for kb {kb_id}")

    return get_json_result(data={"mindmap_task_id": task_id})


@manager.route("/trace_mindmap", methods=["GET"])  # noqa: F821
@login_required
def trace_mindmap():
    kb_id = request.args.get("kb_id", "")
    if not kb_id:
        return get_error_data_result(message='Lack of "KB ID"')

    ok, kb = KnowledgebaseService.get_by_id(kb_id)
    if not ok:
        return get_error_data_result(message="Invalid Knowledgebase ID")

    task_id = kb.mindmap_task_id
    if not task_id:
        return get_json_result(data={})

    ok, task = TaskService.get_by_id(task_id)
    if not ok:
        return get_error_data_result(message="Mindmap Task Not Found or Error Occurred")

    return get_json_result(data=task.to_dict())


@manager.route("/unbind_task", methods=["DELETE"])  # noqa: F821
@login_required
def delete_kb_task():
    kb_id = request.args.get("kb_id", "")
    if not kb_id:
        return get_error_data_result(message='Lack of "KB ID"')
    ok, kb = KnowledgebaseService.get_by_id(kb_id)
    if not ok:
        return get_json_result(data=True)

    pipeline_task_type = request.args.get("pipeline_task_type", "")
    if not pipeline_task_type or pipeline_task_type not in [PipelineTaskType.GRAPH_RAG, PipelineTaskType.RAPTOR, PipelineTaskType.MINDMAP]:
        return get_error_data_result(message="Invalid task type")

    def cancel_task(task_id):
        REDIS_CONN.set(f"{task_id}-cancel", "x")

    kb_task_id_field: str = ""
    kb_task_finish_at: str = ""
    match pipeline_task_type:
        case PipelineTaskType.GRAPH_RAG:
            kb_task_id_field = "graphrag_task_id"
            task_id = kb.graphrag_task_id
            kb_task_finish_at = "graphrag_task_finish_at"
            cancel_task(task_id)
            settings.docStoreConn.delete({"knowledge_graph_kwd": ["graph", "subgraph", "entity", "relation"]}, search.index_name(kb.tenant_id), kb_id)
        case PipelineTaskType.RAPTOR:
            kb_task_id_field = "raptor_task_id"
            task_id = kb.raptor_task_id
            kb_task_finish_at = "raptor_task_finish_at"
            cancel_task(task_id)
            settings.docStoreConn.delete({"raptor_kwd": ["raptor"]}, search.index_name(kb.tenant_id), kb_id)
        case PipelineTaskType.MINDMAP:
            kb_task_id_field = "mindmap_task_id"
            task_id = kb.mindmap_task_id
            kb_task_finish_at = "mindmap_task_finish_at"
            cancel_task(task_id)
        case _:
            return get_error_data_result(message="Internal Error: Invalid task type")


    ok = KnowledgebaseService.update_by_id(kb_id, {kb_task_id_field: "", kb_task_finish_at: None})
    if not ok:
        return server_error_response(f"Internal error: cannot delete task {pipeline_task_type}")

    return get_json_result(data=True)

@manager.route("/check_embedding", methods=["post"])  # noqa: F821
@login_required
async def check_embedding():

    def _guess_vec_field(src: dict) -> str | None:
        for k in src or {}:
            if k.endswith("_vec"):
                return k
        return None

    def _as_float_vec(v):
        if v is None:
            return []
        if isinstance(v, str):
            return [float(x) for x in v.split("\t") if x != ""]
        if isinstance(v, (list, tuple, np.ndarray)):
            return [float(x) for x in v]
        return []

    def _to_1d(x):
        a = np.asarray(x, dtype=np.float32)
        return a.reshape(-1)

    def _cos_sim(a, b, eps=1e-12):
        a = _to_1d(a)
        b = _to_1d(b)
        na = np.linalg.norm(a)
        nb = np.linalg.norm(b)
        if na < eps or nb < eps:
            return 0.0
        return float(np.dot(a, b) / (na * nb))

    def sample_random_chunks_with_vectors(
        docStoreConn,
        tenant_id: str,
        kb_id: str,
        n: int = 5,
        base_fields=("docnm_kwd","doc_id","content_with_weight","page_num_int","position_int","top_int"),
    ):
        index_nm = search.index_name(tenant_id)

        res0 = docStoreConn.search(
            select_fields=[], highlight_fields=[],
            condition={"kb_id": kb_id, "available_int": 1},
            match_expressions=[], order_by=OrderByExpr(),
            offset=0, limit=1,
            index_names=index_nm, knowledgebase_ids=[kb_id]
        )
        total = docStoreConn.get_total(res0)
        if total <= 0:
            return []

        n = min(n, total)
        offsets = sorted(random.sample(range(min(total,1000)), n))
        out = []

        for off in offsets:
            res1 = docStoreConn.search(
                select_fields=list(base_fields),
                highlight_fields=[],
                condition={"kb_id": kb_id, "available_int": 1},
                match_expressions=[], order_by=OrderByExpr(),
                offset=off, limit=1,
                index_names=index_nm, knowledgebase_ids=[kb_id]
            )
            ids = docStoreConn.get_doc_ids(res1)
            if not ids:
                continue

            cid = ids[0]
            full_doc = docStoreConn.get(cid, index_nm, [kb_id]) or {}
            vec_field = _guess_vec_field(full_doc)
            vec = _as_float_vec(full_doc.get(vec_field))

            out.append({
                "chunk_id": cid,
                "kb_id": kb_id,
                "doc_id": full_doc.get("doc_id"),
                "doc_name": full_doc.get("docnm_kwd"),
                "vector_field": vec_field,
                "vector_dim": len(vec),
                "vector": vec,
                "page_num_int": full_doc.get("page_num_int"),
                "position_int": full_doc.get("position_int"),
                "top_int": full_doc.get("top_int"),
                "content_with_weight": full_doc.get("content_with_weight") or "",
                "question_kwd": full_doc.get("question_kwd") or []
            })
        return out

    def _clean(s: str) -> str:
        s = re.sub(r"</?(table|td|caption|tr|th)( [^<>]{0,12})?>", " ", s or "")
        return s if s else "None"
    req = await get_request_json()
    kb_id = req.get("kb_id", "")
    tenant_embd_id = req.get("tenant_embd_id")
    embd_id = req.get("embd_id", "")
    n = int(req.get("check_num", 5))
    _, kb = KnowledgebaseService.get_by_id(kb_id)
    tenant_id = kb.tenant_id
    if tenant_embd_id:
        embd_model_config = get_model_config_by_id(tenant_embd_id)
    elif embd_id:
        embd_model_config = get_model_config_by_type_and_name(tenant_id, LLMType.EMBEDDING, embd_id)
    else:
        return get_error_data_result("`tenant_embd_id` or `embd_id` is required.")
    emb_mdl = LLMBundle(tenant_id, embd_model_config)
    samples = sample_random_chunks_with_vectors(settings.docStoreConn, tenant_id=tenant_id, kb_id=kb_id, n=n)

    results, eff_sims = [], []
    for ck in samples:
        title = ck.get("doc_name") or "Title"
        txt_in = "\n".join(ck.get("question_kwd") or []) or ck.get("content_with_weight") or ""
        txt_in = _clean(txt_in)
        if not txt_in:
            results.append({"chunk_id": ck["chunk_id"], "reason": "no_text"})
            continue

        if not ck.get("vector"):
            results.append({"chunk_id": ck["chunk_id"], "reason": "no_stored_vector"})
            continue

        try:
            v, _ = emb_mdl.encode([title, txt_in])
            assert len(v[1]) == len(ck["vector"]), f"The dimension ({len(v[1])}) of given embedding model is different from the original ({len(ck['vector'])})"
            sim_content = _cos_sim(v[1], ck["vector"])
            title_w = 0.1
            qv_mix = title_w * v[0] + (1 - title_w) * v[1]
            sim_mix = _cos_sim(qv_mix, ck["vector"])
            sim = sim_content
            mode = "content_only"
            if sim_mix > sim:
                sim = sim_mix
                mode = "title+content"
        except Exception as e:
            return get_error_data_result(message=f"Embedding failure. {e}")

        eff_sims.append(sim)
        results.append({
            "chunk_id": ck["chunk_id"],
            "doc_id": ck["doc_id"],
            "doc_name": ck["doc_name"],
            "vector_field": ck["vector_field"],
            "vector_dim": ck["vector_dim"],
            "cos_sim": round(sim, 6),
        })

    summary = {
        "kb_id": kb_id,
        "model": embd_id,
        "sampled": len(samples),
        "valid": len(eff_sims),
        "avg_cos_sim": round(float(np.mean(eff_sims)) if eff_sims else 0.0, 6),
        "min_cos_sim": round(float(np.min(eff_sims)) if eff_sims else 0.0, 6),
        "max_cos_sim": round(float(np.max(eff_sims)) if eff_sims else 0.0, 6),
        "match_mode": mode,
    }
    if summary["avg_cos_sim"] > 0.9:
        return get_json_result(data={"summary": summary, "results": results})
    return get_json_result(code=RetCode.NOT_EFFECTIVE, message="Embedding model switch failed: the average similarity between old and new vectors is below 0.9, indicating incompatible vector spaces.", data={"summary": summary, "results": results})
