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
#  limitations under the License
#
import json
import logging
import os.path
import pathlib
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from quart import request, make_response
from api.apps import current_user, login_required
from api.common.check_team_permission import check_kb_team_permission
from api.constants import FILE_NAME_LEN_LIMIT, IMG_BASE64_PREFIX, MAX_ID_LIST_SIZE
from api.db import VALID_FILE_TYPES, FileType
from api.db.db_models import Task, Document, Knowledgebase
from api.db.services import duplicate_name
from api.db.services.document_service import DocumentService, doc_upload_and_parse
from api.db.services.doc_metadata_service import DocMetadataService
from common.metadata_utils import meta_filter, convert_conditions, turn2jsonschema
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.task_service import TaskService, cancel_all_task_of
from api.db.services.user_service import UserTenantService
from common.misc_utils import get_uuid, thread_pool_exec
from api.utils.api_utils import (
    get_data_error_result,
    get_json_result,
    server_error_response,
    validate_request,
    get_request_json,
)
from api.utils.file_utils import filename_type, thumbnail
from common.file_utils import get_project_base_directory
from common.constants import RetCode, VALID_TASK_STATUS, ParserType, TaskStatus
from api.utils.web_utils import CONTENT_TYPE_MAP, apply_safe_file_response_headers, html2pdf, is_valid_url
from deepdoc.parser.html_parser import RAGFlowHtmlParser
from rag.nlp import search, rag_tokenizer
from rag.utils.milvus_sync import submit_milvus_tag_sync, submit_milvus_ext_sync
from common import settings
from common.doc_store.doc_store_base import OrderByExpr
from api.db.services import bulk_parse_service


# ── 自由文本 / 批量接口的护栏常量 ─────────────────────────────────────
# 防止单条请求把全表带挂或 OOM 服务端。MySQL LONGTEXT 上限 4GB，
# 但 ragflow 业务侧只是为了"长链接 + 一段 JSON"，1MB 足够覆盖 99.9% 场景。
MAX_EXT_JSON_BYTES = 1 << 20  # 1 MiB
# bulk 接口一次最多处理 1000 个 doc_id：每个 doc 6 次 DB/ES 调用，1000 个串行 ~6000 调用，
# 超过会让请求线程长时间占用且 Milvus 异步同步任务也会堆。
MAX_BULK_DOC_IDS = 1000

# tags / customer_tags 双字段共用接口的字段映射
# field 入参（HTTP body）→ (Document 列名, chunk 索引字段名)
_TAG_FIELD_MAP = {
    "tags": ("tags", "tag_kwd"),
    "customer_tags": ("customer_tags", "customer_tag_kwd"),
}


def _resolve_tag_field(field: str | None) -> tuple[str, str] | None:
    """统一 field 解析：'tags' / 'customer_tags' → (column, chunk_field)；
    None / 未知值返回 None 让调用方报 400。**调用方必须用 req.get('field', 'tags')
    而非 req.get('field')**，保证旧 caller 不传 field 时按 tags 走，向后兼容。
    """
    if not field:
        return None
    return _TAG_FIELD_MAP.get(field)


def _doc_ids_from_docstore_for_tag(tenant_id: str, kb_id: str, tag: str,
                                   chunk_field: str = "tag_kwd") -> set[str]:
    """Collect distinct document IDs that have at least one chunk with the given tag value
    on chunk_field (tag_kwd or customer_tag_kwd)."""
    idx_nm = search.index_name(tenant_id)
    if not settings.docStoreConn.index_exist(idx_nm, kb_id):
        return set()
    safe_tag = (tag or "").strip()
    if not safe_tag:
        return set()
    doc_ids: set[str] = set()
    batch = 2000
    offset = 0
    order_by = OrderByExpr()
    cond = {chunk_field: [safe_tag]}
    while True:
        res = settings.docStoreConn.search(
            ["doc_id"],
            [],
            cond,
            [],
            order_by,
            offset,
            batch,
            idx_nm,
            [kb_id],
        )
        total = settings.docStoreConn.get_total(res)
        fields_map = settings.docStoreConn.get_fields(res, ["doc_id"])
        for _chunk_id, m in fields_map.items():
            did = m.get("doc_id")
            if not did:
                continue
            if isinstance(did, list):
                for x in did:
                    if x:
                        doc_ids.add(str(x))
            else:
                doc_ids.add(str(did))
        if not fields_map:
            break
        offset += batch
        if offset >= total:
            break
    return doc_ids


def _collect_doc_ids_for_tags(tenant_id: str, kb_id: str, tags: list,
                              chunk_field: str = "tag_kwd") -> set[str]:
    """Union of documents matching any of the given tag values (OR) on chunk_field."""
    out: set[str] = set()
    seen: set[str] = set()
    for raw in tags:
        if not isinstance(raw, str):
            continue
        t = raw.strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out |= _doc_ids_from_docstore_for_tag(tenant_id, kb_id, t, chunk_field=chunk_field)
    return out


def _is_safe_download_filename(name: str) -> bool:
    if not name or name in {".", ".."}:
        return False
    if "\x00" in name or len(name) > 255:
        return False
    if name != PurePosixPath(name).name:
        return False
    if name != PureWindowsPath(name).name:
        return False
    return True


@manager.route("/upload", methods=["POST"])  # noqa: F821
@login_required
@validate_request("kb_id")
async def upload():
    form = await request.form
    kb_id = form.get("kb_id")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)
    files = await request.files
    if "file" not in files:
        return get_json_result(data=False, message="No file part!", code=RetCode.ARGUMENT_ERROR)

    # Get tags from form data
    tags_str = form.get("tags", "[]")
    try:
        tags = json.loads(tags_str)
    except Exception as e:
        logging.error(f"Failed to parse tags: {e}")
        tags = []

    # Get customer_tags from form data (与 tags 同形态，用户人工编辑的客户标签)
    customer_tags_str = form.get("customer_tags", "[]")
    try:
        customer_tags = json.loads(customer_tags_str)
        if not isinstance(customer_tags, list) or not all(isinstance(t, str) for t in customer_tags):
            customer_tags = []
    except Exception as e:
        logging.error(f"Failed to parse customer_tags: {e}")
        customer_tags = []

    # Get ext_json from form data (free-form text/JSON string)
    ext_json = form.get("ext_json", "") or ""
    if not isinstance(ext_json, str):
        ext_json = ""
    if len(ext_json.encode("utf-8")) > MAX_EXT_JSON_BYTES:
        return get_json_result(
            data=False,
            message=f"ext_json too large (max {MAX_EXT_JSON_BYTES} bytes).",
            code=RetCode.ARGUMENT_ERROR,
        )

    file_objs = files.getlist("file")
    def _close_file_objs(objs):
        for obj in objs:
            try:
                obj.close()
            except Exception:
                try:
                    obj.stream.close()
                except Exception:
                    pass
    for file_obj in file_objs:
        if file_obj.filename == "":
            _close_file_objs(file_objs)
            return get_json_result(data=False, message="No file selected!", code=RetCode.ARGUMENT_ERROR)
        if len(file_obj.filename.encode("utf-8")) > FILE_NAME_LEN_LIMIT:
            _close_file_objs(file_objs)
            return get_json_result(data=False, message=f"File name must be {FILE_NAME_LEN_LIMIT} bytes or less.", code=RetCode.ARGUMENT_ERROR)

    e, kb = KnowledgebaseService.get_by_id(kb_id)
    if not e:
        raise LookupError("Can't find this dataset!")
    if not check_kb_team_permission(kb, current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

    err, files = await thread_pool_exec(FileService.upload_document, kb, file_objs, current_user.id, tags=tags, customer_tags=customer_tags, ext_json=ext_json)
    if err:
        files = [f[0] for f in files] if files else []
        return get_json_result(data=files, message="\n".join(err), code=RetCode.SERVER_ERROR)

    if not files:
        return get_json_result(data=files, message="There seems to be an issue with your file format. Please verify it is correct and not corrupted.", code=RetCode.DATA_ERROR)
    files = [f[0] for f in files]  # remove the blob

    return get_json_result(data=files)


@manager.route("/web_crawl", methods=["POST"])  # noqa: F821
@login_required
@validate_request("kb_id", "name", "url")
async def web_crawl():
    form = await request.form
    kb_id = form.get("kb_id")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)
    name = form.get("name")
    url = form.get("url")
    if not is_valid_url(url):
        return get_json_result(data=False, message="The URL format is invalid", code=RetCode.ARGUMENT_ERROR)
    e, kb = KnowledgebaseService.get_by_id(kb_id)
    if not e:
        raise LookupError("Can't find this dataset!")
    if not check_kb_team_permission(kb, current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

    blob = html2pdf(url)
    if not blob:
        return server_error_response(ValueError("Download failure."))

    root_folder = FileService.get_root_folder(current_user.id)
    pf_id = root_folder["id"]
    FileService.init_knowledgebase_docs(pf_id, current_user.id)
    kb_root_folder = FileService.get_kb_folder(current_user.id)
    kb_folder = FileService.new_a_file_from_kb(kb.tenant_id, kb.name, kb_root_folder["id"])

    try:
        filename = duplicate_name(DocumentService.query, name=name + ".pdf", kb_id=kb.id)
        filetype = filename_type(filename)
        if filetype == FileType.OTHER.value:
            raise RuntimeError("This type of file has not been supported yet!")

        location = filename
        while settings.STORAGE_IMPL.obj_exist(kb_id, location):
            location += "_"
        settings.STORAGE_IMPL.put(kb_id, location, blob)
        doc = {
            "id": get_uuid(),
            "kb_id": kb.id,
            "parser_id": kb.parser_id,
            "parser_config": kb.parser_config,
            "created_by": current_user.id,
            "type": filetype,
            "name": filename,
            "location": location,
            "size": len(blob),
            "thumbnail": thumbnail(filename, blob),
            "suffix": Path(filename).suffix.lstrip("."),
        }
        if doc["type"] == FileType.VISUAL:
            doc["parser_id"] = ParserType.PICTURE.value
        if doc["type"] == FileType.AURAL:
            doc["parser_id"] = ParserType.AUDIO.value
        if re.search(r"\.(ppt|pptx|pages)$", filename):
            doc["parser_id"] = ParserType.PRESENTATION.value
        if re.search(r"\.(eml)$", filename):
            doc["parser_id"] = ParserType.EMAIL.value
        DocumentService.insert(doc)
        FileService.add_file_from_kb(doc, kb_folder["id"], kb.tenant_id)
    except Exception as e:
        return server_error_response(e)
    return get_json_result(data=True)


@manager.route("/create", methods=["POST"])  # noqa: F821
@login_required
@validate_request("name", "kb_id")
async def create():
    req = await get_request_json()
    kb_id = req["kb_id"]
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)
    if len(req["name"].encode("utf-8")) > FILE_NAME_LEN_LIMIT:
        return get_json_result(data=False, message=f"File name must be {FILE_NAME_LEN_LIMIT} bytes or less.", code=RetCode.ARGUMENT_ERROR)

    if req["name"].strip() == "":
        return get_json_result(data=False, message="File name can't be empty.", code=RetCode.ARGUMENT_ERROR)
    req["name"] = req["name"].strip()

    try:
        e, kb = KnowledgebaseService.get_by_id(kb_id)
        if not e:
            return get_data_error_result(message="Can't find this dataset!")

        if DocumentService.query(name=req["name"], kb_id=kb_id):
            return get_data_error_result(message="存在重名请修改文件名")

        kb_root_folder = FileService.get_kb_folder(kb.tenant_id)
        if not kb_root_folder:
            return get_data_error_result(message="Cannot find the root folder.")
        kb_folder = FileService.new_a_file_from_kb(
            kb.tenant_id,
            kb.name,
            kb_root_folder["id"],
        )
        if not kb_folder:
            return get_data_error_result(message="Cannot find the kb folder for this file.")

        doc = DocumentService.insert(
            {
                "id": get_uuid(),
                "kb_id": kb.id,
                "parser_id": kb.parser_id,
                "pipeline_id": kb.pipeline_id,
                "parser_config": kb.parser_config,
                "created_by": current_user.id,
                "type": FileType.VIRTUAL,
                "name": req["name"],
                "suffix": Path(req["name"]).suffix.lstrip("."),
                "location": "",
                "size": 0,
            }
        )

        FileService.add_file_from_kb(doc.to_dict(), kb_folder["id"], kb.tenant_id)

        return get_json_result(data=doc.to_json())
    except Exception as e:
        return server_error_response(e)


@manager.route("/list", methods=["POST"])  # noqa: F821
@login_required
async def list_docs():
    kb_id = request.args.get("kb_id")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)
        
    tenants = UserTenantService.query(user_id=current_user.id)
    for tenant in tenants:
        if KnowledgebaseService.query(tenant_id=tenant.tenant_id, id=kb_id):
            break
    else:
        return get_json_result(data=False, message="Only owner of dataset authorized for this operation.", code=RetCode.OPERATING_ERROR)
    keywords = request.args.get("keywords", "")

    page_number = int(request.args.get("page", 0))
    items_per_page = int(request.args.get("page_size", 0))
    orderby = request.args.get("orderby", "create_time")
    if request.args.get("desc", "true").lower() == "false":
        desc = False
    else:
        desc = True
    create_time_from = int(request.args.get("create_time_from", 0))
    create_time_to = int(request.args.get("create_time_to", 0))

    req = await get_request_json()

    return_empty_metadata = req.get("return_empty_metadata", False)
    if isinstance(return_empty_metadata, str):
        return_empty_metadata = return_empty_metadata.lower() == "true"

    run_status = req.get("run_status", [])
    if run_status:
        invalid_status = {s for s in run_status if s not in VALID_TASK_STATUS}
        if invalid_status:
            return get_data_error_result(message=f"Invalid filter run status conditions: {', '.join(invalid_status)}")

    types = req.get("types", [])
    if types:
        invalid_types = {t for t in types if t not in VALID_FILE_TYPES}
        if invalid_types:
            return get_data_error_result(message=f"Invalid filter conditions: {', '.join(invalid_types)} type{'s' if len(invalid_types) > 1 else ''}")

    suffix = req.get("suffix", [])
    tags = req.get("tags", [])
    has_empty_tags = req.get("has_empty_tags", False)
    has_non_empty_tags = req.get("has_non_empty_tags", False)
    customer_tags = req.get("customer_tags", [])
    has_empty_customer_tags = req.get("has_empty_customer_tags", False)
    has_non_empty_customer_tags = req.get("has_non_empty_customer_tags", False)

    # ids 支持 list[str] 或 "id1,id2" 字符串,供 Java 侧按 doc id 批量拉取
    ids = req.get("ids", [])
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
    ext_keyword = req.get("ext_keyword", "")
    if ext_keyword is not None and not isinstance(ext_keyword, str):
        ext_keyword = str(ext_keyword)
    ext_keyword = (ext_keyword or "").strip()
    has_empty_ext = req.get("has_empty_ext", False)
    has_non_empty_ext = req.get("has_non_empty_ext", False)
    metadata_condition = req.get("metadata_condition", {}) or {}
    metadata = req.get("metadata", {}) or {}
    if isinstance(metadata, dict) and metadata.get("empty_metadata"):
        return_empty_metadata = True
        metadata = {k: v for k, v in metadata.items() if k != "empty_metadata"}
    if return_empty_metadata:
        metadata_condition = {}
        metadata = {}
    else:
        if metadata_condition and not isinstance(metadata_condition, dict):
            return get_data_error_result(message="metadata_condition must be an object.")
        if metadata and not isinstance(metadata, dict):
            return get_data_error_result(message="metadata must be an object.")

    doc_ids_filter = None
    metas = None
    if metadata_condition or metadata:
        metas = DocMetadataService.get_flatted_meta_by_kbs([kb_id])

    if metadata_condition:
        doc_ids_filter = set(meta_filter(metas, convert_conditions(metadata_condition), metadata_condition.get("logic", "and")))
        if metadata_condition.get("conditions") and not doc_ids_filter:
            return get_json_result(data={"total": 0, "docs": []})

    if metadata:
        metadata_doc_ids = None
        for key, values in metadata.items():
            if not values:
                continue
            if not isinstance(values, list):
                values = [values]
            values = [str(v) for v in values if v is not None and str(v).strip()]
            if not values:
                continue
            key_doc_ids = set()
            for value in values:
                key_doc_ids.update(metas.get(key, {}).get(value, []))
            if metadata_doc_ids is None:
                metadata_doc_ids = key_doc_ids
            else:
                metadata_doc_ids &= key_doc_ids
            if not metadata_doc_ids:
                return get_json_result(data={"total": 0, "docs": []})
        if metadata_doc_ids is not None:
            if doc_ids_filter is None:
                doc_ids_filter = metadata_doc_ids
            else:
                doc_ids_filter &= metadata_doc_ids
            if not doc_ids_filter:
                return get_json_result(data={"total": 0, "docs": []})

    if doc_ids_filter is not None:
        doc_ids_filter = list(doc_ids_filter)

    try:
        docs, tol = DocumentService.get_by_kb_id(
            kb_id,
            page_number,
            items_per_page,
            orderby,
            desc,
            keywords,
            run_status,
            types,
            suffix,
            doc_ids_filter,
            return_empty_metadata=return_empty_metadata,
            tags_filter=tags,
            has_empty_tags=has_empty_tags,
            has_non_empty_tags=has_non_empty_tags,
            customer_tags_filter=customer_tags,
            has_empty_customer_tags=has_empty_customer_tags,
            has_non_empty_customer_tags=has_non_empty_customer_tags,
            ext_keyword=ext_keyword,
            has_empty_ext=has_empty_ext,
            has_non_empty_ext=has_non_empty_ext,
            ids=ids,
        )

        if create_time_from or create_time_to:
            filtered_docs = []
            for doc in docs:
                doc_create_time = doc.get("create_time", 0)
                if (create_time_from == 0 or doc_create_time >= create_time_from) and (create_time_to == 0 or doc_create_time <= create_time_to):
                    filtered_docs.append(doc)
            docs = filtered_docs

        for doc_item in docs:
            if doc_item["thumbnail"] and not doc_item["thumbnail"].startswith(IMG_BASE64_PREFIX):
                doc_item["thumbnail"] = f"/v1/document/image/{kb_id}-{doc_item['thumbnail']}"
            if doc_item.get("source_type"):
                doc_item["source_type"] = doc_item["source_type"].split("/")[0]
            if doc_item["parser_config"].get("metadata"):
                doc_item["parser_config"]["metadata"] = turn2jsonschema(doc_item["parser_config"]["metadata"])

        return get_json_result(data={"total": tol, "docs": docs})
    except Exception as e:
        return server_error_response(e)


@manager.route("/filter", methods=["POST"])  # noqa: F821
@login_required
async def get_filter():
    req = await get_request_json()

    kb_id = req.get("kb_id")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)
    tenants = UserTenantService.query(user_id=current_user.id)
    for tenant in tenants:
        if KnowledgebaseService.query(tenant_id=tenant.tenant_id, id=kb_id):
            break
    else:
        return get_json_result(data=False, message="Only owner of dataset authorized for this operation.", code=RetCode.OPERATING_ERROR)

    keywords = req.get("keywords", "")

    suffix = req.get("suffix", [])

    run_status = req.get("run_status", [])
    if run_status:
        invalid_status = {s for s in run_status if s not in VALID_TASK_STATUS}
        if invalid_status:
            return get_data_error_result(message=f"Invalid filter run status conditions: {', '.join(invalid_status)}")

    types = req.get("types", [])
    if types:
        invalid_types = {t for t in types if t not in VALID_FILE_TYPES}
        if invalid_types:
            return get_data_error_result(message=f"Invalid filter conditions: {', '.join(invalid_types)} type{'s' if len(invalid_types) > 1 else ''}")

    try:
        filter, total = DocumentService.get_filter_by_kb_id(kb_id, keywords, run_status, types, suffix)
        return get_json_result(data={"total": total, "filter": filter})
    except Exception as e:
        return server_error_response(e)


@manager.route("/infos", methods=["POST"])  # noqa: F821
@login_required
async def doc_infos():
    req = await get_request_json()
    doc_ids = req["doc_ids"]
    for doc_id in doc_ids:
        if not DocumentService.accessible(doc_id, current_user.id):
            return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)
    docs = DocumentService.get_by_ids(doc_ids)
    docs_list = list(docs.dicts())
    # Add meta_fields for each document
    for doc in docs_list:
        doc["meta_fields"] = DocMetadataService.get_document_metadata(doc["id"])
    return get_json_result(data=docs_list)


@manager.route("/metadata/summary", methods=["POST"])  # noqa: F821
@login_required
async def metadata_summary():
    req = await get_request_json()
    kb_id = req.get("kb_id")
    doc_ids = req.get("doc_ids")
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)

    tenants = UserTenantService.query(user_id=current_user.id)
    for tenant in tenants:
        if KnowledgebaseService.query(tenant_id=tenant.tenant_id, id=kb_id):
            break
    else:
        return get_json_result(data=False, message="Only owner of dataset authorized for this operation.", code=RetCode.OPERATING_ERROR)

    try:
        summary = DocMetadataService.get_metadata_summary(kb_id, doc_ids)
        return get_json_result(data={"summary": summary})
    except Exception as e:
        return server_error_response(e)


@manager.route("/metadata/update", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_ids")
async def metadata_update():
    req = await get_request_json()
    kb_id = req.get("kb_id")
    document_ids = req.get("doc_ids")
    updates = req.get("updates", []) or []
    deletes = req.get("deletes", []) or []

    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)

    if not isinstance(updates, list) or not isinstance(deletes, list):
        return get_json_result(data=False, message="updates and deletes must be lists.", code=RetCode.ARGUMENT_ERROR)

    for upd in updates:
        if not isinstance(upd, dict) or not upd.get("key") or "value" not in upd:
            return get_json_result(data=False, message="Each update requires key and value.", code=RetCode.ARGUMENT_ERROR)
    for d in deletes:
        if not isinstance(d, dict) or not d.get("key"):
            return get_json_result(data=False, message="Each delete requires key.", code=RetCode.ARGUMENT_ERROR)

    updated = DocMetadataService.batch_update_metadata(kb_id, document_ids, updates, deletes)
    return get_json_result(data={"updated": updated, "matched_docs": len(document_ids)})


@manager.route("/update_metadata_setting", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_id", "metadata")
async def update_metadata_setting():
    req = await get_request_json()
    if not DocumentService.accessible(req["doc_id"], current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

    e, doc = DocumentService.get_by_id(req["doc_id"])
    if not e:
        return get_data_error_result(message="Document not found!")

    DocumentService.update_parser_config(doc.id, {"metadata": req["metadata"]})
    e, doc = DocumentService.get_by_id(doc.id)
    if not e:
        return get_data_error_result(message="Document not found!")

    return get_json_result(data=doc.to_dict())


@manager.route("/thumbnails", methods=["GET"])  # noqa: F821
# @login_required
def thumbnails():
    doc_ids = request.args.getlist("doc_ids")
    if not doc_ids:
        return get_json_result(data=False, message='Lack of "Document ID"', code=RetCode.ARGUMENT_ERROR)

    try:
        docs = DocumentService.get_thumbnails(doc_ids)

        for doc_item in docs:
            if doc_item["thumbnail"] and not doc_item["thumbnail"].startswith(IMG_BASE64_PREFIX):
                doc_item["thumbnail"] = f"/v1/document/image/{doc_item['kb_id']}-{doc_item['thumbnail']}"

        return get_json_result(data={d["id"]: d["thumbnail"] for d in docs})
    except Exception as e:
        return server_error_response(e)


@manager.route("/change_status", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_ids", "status")
async def change_status():
    req = await get_request_json()
    doc_ids = req.get("doc_ids", [])
    status = str(req.get("status", ""))

    if status not in ["0", "1"]:
        return get_json_result(data=False, message='"Status" must be either 0 or 1!', code=RetCode.ARGUMENT_ERROR)

    result = {}
    has_error = False
    for doc_id in doc_ids:
        if not DocumentService.accessible(doc_id, current_user.id):
            result[doc_id] = {"error": "No authorization."}
            has_error = True
            continue

        try:
            e, doc = DocumentService.get_by_id(doc_id)
            if not e:
                result[doc_id] = {"error": "No authorization."}
                has_error = True
                continue
            e, kb = KnowledgebaseService.get_by_id(doc.kb_id)
            if not e:
                result[doc_id] = {"error": "Can't find this dataset!"}
                has_error = True
                continue
            current_status = str(doc.status)
            if current_status == status:
                result[doc_id] = {"status": status}
                continue
            if not DocumentService.update_by_id(doc_id, {"status": str(status)}):
                result[doc_id] = {"error": "Database error (Document update)!"}
                has_error = True
                continue

            status_int = int(status)
            if getattr(doc, "chunk_num", 0) > 0:
                try:
                    ok = settings.docStoreConn.update(
                        {"doc_id": doc_id},
                        {"available_int": status_int},
                        search.index_name(kb.tenant_id),
                        doc.kb_id,
                    )
                except Exception as exc:
                    msg = str(exc)
                    if "3022" in msg:
                        result[doc_id] = {"error": "Document store table missing."}
                    else:
                        result[doc_id] = {"error": f"Document store update failed: {msg}"}
                    has_error = True
                    continue
                if not ok:
                    result[doc_id] = {"error": "Database error (docStore update)!"}
                    has_error = True
                    continue
            result[doc_id] = {"status": status}
        except Exception as e:
            result[doc_id] = {"error": f"Internal server error: {str(e)}"}
            has_error = True

    if has_error:
        return get_json_result(data=result, message="Partial failure", code=RetCode.SERVER_ERROR)
    return get_json_result(data=result)


@manager.route("/rm", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_id")
async def rm():
    req = await get_request_json()
    doc_ids = req["doc_id"]
    if isinstance(doc_ids, str):
        doc_ids = [doc_ids]

    for doc_id in doc_ids:
        if not DocumentService.accessible4deletion(doc_id, current_user.id):
            return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

    errors = await thread_pool_exec(FileService.delete_docs, doc_ids, current_user.id)

    if errors:
        return get_json_result(data=False, message=errors, code=RetCode.SERVER_ERROR)

    return get_json_result(data=True)


@manager.route("/rm_by_tags", methods=["POST"])  # noqa: F821
@login_required
async def rm_by_tags():
    """Delete documents whose chunks carry any of the given tag values. Optional dry_run for counts only.
    field='tags' (default, 业务标签) | 'customer_tags' (客户标签)。旧 caller 不传 field 时按 tags 走，向后兼容。
    """
    req = await get_request_json()
    kb_id = req.get("kb_id")
    tags = req.get("tags")
    field = req.get("field", "tags")
    dry_run = bool(req.get("dry_run", False))
    if not kb_id:
        return get_json_result(data=False, message='Lack of "KB ID"', code=RetCode.ARGUMENT_ERROR)
    if not isinstance(tags, list) or not tags:
        return get_json_result(data=False, message="tags must be a non-empty list.", code=RetCode.ARGUMENT_ERROR)
    resolved = _resolve_tag_field(field)
    if not resolved:
        return get_json_result(data=False,
                               message="field must be 'tags' or 'customer_tags'.",
                               code=RetCode.ARGUMENT_ERROR)
    _column, chunk_field = resolved
    if not KnowledgebaseService.accessible(kb_id, current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)
    e, kb = KnowledgebaseService.get_by_id(kb_id)
    if not e:
        return get_json_result(data=False, message="Dataset not found.", code=RetCode.ARGUMENT_ERROR)

    tenant_id = kb.tenant_id
    raw_doc_ids = _collect_doc_ids_for_tags(tenant_id, kb_id, tags, chunk_field=chunk_field)
    running_skipped = 0
    auth_skipped = 0
    to_delete: list[str] = []
    for doc_id in raw_doc_ids:
        if not DocumentService.accessible4deletion(doc_id, current_user.id):
            auth_skipped += 1
            continue
        e2, doc = DocumentService.get_by_id(doc_id)
        if not e2:
            continue
        if str(doc.run) == TaskStatus.RUNNING.value:
            running_skipped += 1
            continue
        to_delete.append(doc_id)

    payload = {
        "matched_doc_count": len(raw_doc_ids),
        "deletable_count": len(to_delete),
        "running_skipped": running_skipped,
        "auth_skipped": auth_skipped,
    }
    if dry_run:
        return get_json_result(data=payload)

    if not to_delete:
        return get_json_result(data={**payload, "deleted": 0})

    errors = await thread_pool_exec(FileService.delete_docs, to_delete, current_user.id)
    if errors:
        return get_json_result(data=payload, message=errors, code=RetCode.SERVER_ERROR)
    return get_json_result(data={**payload, "deleted": len(to_delete)})


@manager.route("/run", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_ids", "run")
async def run():
    req = await get_request_json()
    uid = current_user.id
    try:
        def _run_sync():
            for doc_id in req["doc_ids"]:
                if not DocumentService.accessible(doc_id, uid):
                    return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

            kb_table_num_map = {}
            for id in req["doc_ids"]:
                info = {"run": str(req["run"]), "progress": 0}
                if str(req["run"]) == TaskStatus.RUNNING.value and req.get("delete", False):
                    info["progress_msg"] = ""
                    info["chunk_num"] = 0
                    info["token_num"] = 0

                tenant_id = DocumentService.get_tenant_id(id)
                if not tenant_id:
                    return get_data_error_result(message="Tenant not found!")
                e, doc = DocumentService.get_by_id(id)
                if not e:
                    return get_data_error_result(message="Document not found!")

                if str(req["run"]) == TaskStatus.CANCEL.value:
                    tasks = list(TaskService.query(doc_id=id))
                    has_unfinished_task = any((task.progress or 0) < 1 for task in tasks)
                    if str(doc.run) in [TaskStatus.RUNNING.value, TaskStatus.CANCEL.value] or has_unfinished_task:
                        cancel_all_task_of(id)
                    else:
                        return get_data_error_result(message="Cannot cancel a task that is not in RUNNING status")
                if all([("delete" not in req or req["delete"]), str(req["run"]) == TaskStatus.RUNNING.value, str(doc.run) == TaskStatus.DONE.value]):
                    DocumentService.clear_chunk_num_when_rerun(doc.id)

                DocumentService.update_by_id(id, info)
                if req.get("delete", False):
                    TaskService.filter_delete([Task.doc_id == id])
                    if settings.docStoreConn.index_exist(search.index_name(tenant_id), doc.kb_id):
                        settings.docStoreConn.delete({"doc_id": id}, search.index_name(tenant_id), doc.kb_id)
                        # Also delete from Milvus
                        if settings.milvusConn and settings.milvusConn.enabled:
                            try:
                                settings.milvusConn.delete_by_doc_id(tenant_id, id)
                            except Exception as e:
                                logging.warning(f"Failed to delete document from Milvus: {e}", exc_info=True)

                if str(req["run"]) == TaskStatus.RUNNING.value:
                    # 重新解析时默认把整个 parser_config 拉齐 KB 最新配置
                    # (LLM / chunk 参数 / graphrag / raptor / metadata 等全部同步),
                    # 与 /kb/update 的 auto-sync 语义对齐:无论 doc 是不是 DONE,
                    # 重跑都用 KB 当前配置。apply_kb 参数仍保留作为入参兼容老调用方,
                    # 行为上无差异 — 任何调用都会自动拉齐。
                    # **BREAKING vs upstream RAGFlow**: 老接口只在 apply_kb=true 才
                    # 同步 3 个字段; 现在默认全字段同步, 调用方需要保留 doc-level 覆盖
                    # 时显式传 skip_kb_apply=true。
                    if req.get("skip_kb_apply"):
                        kb_apply_skipped = True
                    else:
                        kb_apply_skipped = False
                        e, kb = KnowledgebaseService.get_by_id(doc.kb_id)
                        if e and kb.parser_config:
                            new_pc = dict(doc.parser_config or {})
                            new_pc.update(kb.parser_config or {})
                            if new_pc != doc.parser_config:
                                DocumentService.update_parser_config(doc.id, new_pc)
                                doc.parser_config = new_pc
                        elif req.get("apply_kb"):
                            # apply_kb=true 但找不到 KB,保留原 raise 行为
                            raise LookupError("Can't find this dataset!")
                        else:
                            # 找不到 KB(doc 残留 / KB 被删等边界): 不阻塞 RUNNING,
                            # 但留 WARN 让运维感知, 不要静默
                            logging.warning(
                                f"[document run] kb={doc.kb_id} not found for doc={id}; "
                                f"skip parser_config sync (run continues with doc snapshot)"
                            )
                    if kb_apply_skipped:
                        logging.info(
                            f"[document run] skip_kb_apply=true; doc={id} uses its own parser_config snapshot"
                        )
                    doc_dict = doc.to_dict()
                    DocumentService.run(tenant_id, doc_dict, kb_table_num_map)

            return get_json_result(data=True)

        return await thread_pool_exec(_run_sync)
    except Exception as e:
        return server_error_response(e)


@manager.route("/rename", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_id", "name")
async def rename():
    req = await get_request_json()
    uid = current_user.id
    try:
        def _rename_sync():
            if not DocumentService.accessible(req["doc_id"], uid):
                return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

            e, doc = DocumentService.get_by_id(req["doc_id"])
            if not e:
                return get_data_error_result(message="Document not found!")
            if pathlib.Path(req["name"].lower()).suffix != pathlib.Path(doc.name.lower()).suffix:
                return get_json_result(data=False, message="The extension of file can't be changed", code=RetCode.ARGUMENT_ERROR)
            if len(req["name"].encode("utf-8")) > FILE_NAME_LEN_LIMIT:
                return get_json_result(data=False, message=f"File name must be {FILE_NAME_LEN_LIMIT} bytes or less.", code=RetCode.ARGUMENT_ERROR)

            for d in DocumentService.query(name=req["name"], kb_id=doc.kb_id):
                if d.name == req["name"]:
                    return get_data_error_result(message="存在重名请修改文件名")

            if not DocumentService.update_by_id(req["doc_id"], {"name": req["name"]}):
                return get_data_error_result(message="Database error (Document rename)!")

            informs = File2DocumentService.get_by_document_id(req["doc_id"])
            if informs:
                e, file = FileService.get_by_id(informs[0].file_id)
                FileService.update_by_id(file.id, {"name": req["name"]})

            tenant_id = DocumentService.get_tenant_id(req["doc_id"])
            title_tks = rag_tokenizer.tokenize(req["name"])
            es_body = {
                "docnm_kwd": req["name"],
                "title_tks": title_tks,
                "title_sm_tks": rag_tokenizer.fine_grained_tokenize(title_tks),
            }
            if settings.docStoreConn.index_exist(search.index_name(tenant_id), doc.kb_id):
                settings.docStoreConn.update(
                    {"doc_id": req["doc_id"]},
                    es_body,
                    search.index_name(tenant_id),
                    doc.kb_id,
                )
            return get_json_result(data=True)

        return await thread_pool_exec(_rename_sync)

    except Exception as e:
        return server_error_response(e)


@manager.route("/get/<doc_id>", methods=["GET"])  # noqa: F821
@login_required
async def get(doc_id):
    try:
        e, doc = DocumentService.get_by_id(doc_id)
        if not e:
            return get_data_error_result(message="Document not found!")

        b, n = File2DocumentService.get_storage_address(doc_id=doc_id)
        data = await thread_pool_exec(settings.STORAGE_IMPL.get, b, n)
        response = await make_response(data)

        ext = re.search(r"\.([^.]+)$", doc.name.lower())
        ext = ext.group(1) if ext else None
        content_type = None
        if ext:
            fallback_prefix = "image" if doc.type == FileType.VISUAL.value else "application"
            content_type = CONTENT_TYPE_MAP.get(ext, f"{fallback_prefix}/{ext}")
        apply_safe_file_response_headers(response, content_type, ext)
        return response
    except Exception as e:
        return server_error_response(e)


@manager.route("/download/<attachment_id>", methods=["GET"])  # noqa: F821
@login_required
async def download_attachment(attachment_id):
    try:
        ext = request.args.get("ext", "markdown")
        data = await thread_pool_exec(settings.STORAGE_IMPL.get, current_user.id, attachment_id)
        response = await make_response(data)
        content_type = CONTENT_TYPE_MAP.get(ext, f"application/{ext}")
        apply_safe_file_response_headers(response, content_type, ext)

        return response

    except Exception as e:
        return server_error_response(e)


@manager.route("/change_parser", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_id")
async def change_parser():

    req = await get_request_json()
    if not DocumentService.accessible(req["doc_id"], current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

    e, doc = DocumentService.get_by_id(req["doc_id"])
    if not e:
        return get_data_error_result(message="Document not found!")

    def reset_doc():
        nonlocal doc
        e = DocumentService.update_by_id(doc.id, {"pipeline_id": req["pipeline_id"], "parser_id": req["parser_id"], "progress": 0, "progress_msg": "", "run": TaskStatus.UNSTART.value})
        if not e:
            return get_data_error_result(message="Document not found!")
        if doc.token_num > 0:
            e = DocumentService.increment_chunk_num(doc.id, doc.kb_id, doc.token_num * -1, doc.chunk_num * -1, doc.process_duration * -1)
            if not e:
                return get_data_error_result(message="Document not found!")
            tenant_id = DocumentService.get_tenant_id(req["doc_id"])
            if not tenant_id:
                return get_data_error_result(message="Tenant not found!")
            DocumentService.delete_chunk_images(doc, tenant_id)
            if settings.docStoreConn.index_exist(search.index_name(tenant_id), doc.kb_id):
                settings.docStoreConn.delete({"doc_id": doc.id}, search.index_name(tenant_id), doc.kb_id)
                # Also delete from Milvus
                if settings.milvusConn and settings.milvusConn.enabled:
                    try:
                        settings.milvusConn.delete_by_doc_id(tenant_id, doc.id)
                    except Exception as e:
                        logging.warning(f"Failed to delete document from Milvus: {e}", exc_info=True)
        return None

    try:
        if "pipeline_id" in req and req["pipeline_id"] != "":
            if doc.pipeline_id == req["pipeline_id"]:
                return get_json_result(data=True)
            DocumentService.update_by_id(doc.id, {"pipeline_id": req["pipeline_id"]})
            reset_doc()
            return get_json_result(data=True)

        if doc.parser_id.lower() == req["parser_id"].lower():
            if "parser_config" in req:
                if req["parser_config"] == doc.parser_config:
                    return get_json_result(data=True)
            else:
                return get_json_result(data=True)

        if (doc.type == FileType.VISUAL and req["parser_id"] != "picture") or (re.search(r"\.(ppt|pptx|pages)$", doc.name) and req["parser_id"] != "presentation"):
            return get_data_error_result(message="Not supported yet!")
        if "parser_config" in req:
            DocumentService.update_parser_config(doc.id, req["parser_config"])
        reset_doc()
        return get_json_result(data=True)
    except Exception as e:
        return server_error_response(e)


@manager.route("/image/<image_id>", methods=["GET"])  # noqa: F821
# @login_required
async def get_image(image_id):
    try:
        arr = image_id.split("-")
        if len(arr) != 2:
            return get_data_error_result(message="Image not found.")
        bkt, nm = image_id.split("-")
        data = await thread_pool_exec(settings.STORAGE_IMPL.get, bkt, nm)
        response = await make_response(data)
        response.headers.set("Content-Type", "image/JPEG")
        return response
    except Exception as e:
        return server_error_response(e)


@manager.route("/upload_and_parse", methods=["POST"])  # noqa: F821
@login_required
@validate_request("conversation_id")
async def upload_and_parse():
    files = await request.files
    if "file" not in files:
        return get_json_result(data=False, message="No file part!", code=RetCode.ARGUMENT_ERROR)

    file_objs = files.getlist("file")
    for file_obj in file_objs:
        if file_obj.filename == "":
            return get_json_result(data=False, message="No file selected!", code=RetCode.ARGUMENT_ERROR)

    form = await request.form
    doc_ids = doc_upload_and_parse(form.get("conversation_id"), file_objs, current_user.id)
    return get_json_result(data=doc_ids)


@manager.route("/parse", methods=["POST"])  # noqa: F821
@login_required
async def parse():
    req = await get_request_json()
    url = req.get("url", "")
    if url:
        if not is_valid_url(url):
            return get_json_result(data=False, message="The URL format is invalid", code=RetCode.ARGUMENT_ERROR)
        download_path = os.path.join(get_project_base_directory(), "logs/downloads")
        os.makedirs(download_path, exist_ok=True)
        from seleniumwire.webdriver import Chrome, ChromeOptions

        options = ChromeOptions()
        options.add_argument("--headless")
        options.add_argument("--disable-gpu")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_experimental_option("prefs", {"download.default_directory": download_path, "download.prompt_for_download": False, "download.directory_upgrade": True, "safebrowsing.enabled": True})
        driver = Chrome(options=options)
        driver.get(url)
        res_headers = [r.response.headers for r in driver.requests if r and r.response]
        if len(res_headers) > 1:
            sections = RAGFlowHtmlParser().parser_txt(driver.page_source)
            driver.quit()
            return get_json_result(data="\n".join(sections))

        class File:
            filename: str
            filepath: str

            def __init__(self, filename, filepath):
                self.filename = filename
                self.filepath = filepath

            def read(self):
                with open(self.filepath, "rb") as f:
                    return f.read()

        r = re.search(r"filename=\"([^\"]+)\"", str(res_headers))
        if not r or not r.group(1):
            return get_json_result(data=False, message="Can't not identify downloaded file", code=RetCode.ARGUMENT_ERROR)
        filename = r.group(1).strip()
        if not _is_safe_download_filename(filename):
            return get_json_result(data=False, message="Invalid downloaded filename", code=RetCode.ARGUMENT_ERROR)
        filepath = os.path.join(download_path, filename)
        f = File(filename, filepath)
        txt = FileService.parse_docs([f], current_user.id)
        return get_json_result(data=txt)

    files = await request.files
    if "file" not in files:
        return get_json_result(data=False, message="No file part!", code=RetCode.ARGUMENT_ERROR)

    file_objs = files.getlist("file")
    txt = FileService.parse_docs(file_objs, current_user.id)

    return get_json_result(data=txt)


@manager.route("/set_meta", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_id", "meta")
async def set_meta():
    req = await get_request_json()
    if not DocumentService.accessible(req["doc_id"], current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)
    try:
        meta = json.loads(req["meta"])
        if not isinstance(meta, dict):
            return get_json_result(data=False, message="Only dictionary type supported.", code=RetCode.ARGUMENT_ERROR)
        for k, v in meta.items():
            if isinstance(v, list):
                if not all(isinstance(i, (str, int, float)) for i in v):
                    return get_json_result(data=False, message=f"The type is not supported in list: {v}", code=RetCode.ARGUMENT_ERROR)
            elif not isinstance(v, (str, int, float)):
                return get_json_result(data=False, message=f"The type is not supported: {v}", code=RetCode.ARGUMENT_ERROR)
    except Exception as e:
        return get_json_result(data=False, message=f"Json syntax error: {e}", code=RetCode.ARGUMENT_ERROR)
    if not isinstance(meta, dict):
        return get_json_result(data=False, message='Meta data should be in Json map format, like {"key": "value"}', code=RetCode.ARGUMENT_ERROR)

    try:
        e, doc = DocumentService.get_by_id(req["doc_id"])
        if not e:
            return get_data_error_result(message="Document not found!")

        if not DocMetadataService.update_document_metadata(req["doc_id"], meta):
            return get_data_error_result(message="Database error (meta updates)!")

        return get_json_result(data=True)
    except Exception as e:
        return server_error_response(e)


@manager.route("/update_tags", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_id", "tags")
async def update_tags():
    """Update tags on a single document.
    field='tags' (default, 业务标签) | 'customer_tags' (客户标签)。旧 caller 不传 field 时按 tags 走。
    """
    req = await get_request_json()
    doc_id = req["doc_id"]
    tags = req["tags"]
    field = req.get("field", "tags")
    resolved = _resolve_tag_field(field)
    if not resolved:
        return get_json_result(data=False,
                               message="field must be 'tags' or 'customer_tags'.",
                               code=RetCode.ARGUMENT_ERROR)
    column, chunk_field = resolved
    if not DocumentService.accessible(doc_id, current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return get_json_result(data=False, message="Tags must be an array of strings.", code=RetCode.ARGUMENT_ERROR)
    try:
        e, doc = DocumentService.get_by_id(doc_id)
        if not e:
            return get_data_error_result(message="Document not found!")

        # Update MySQL column (tags / customer_tags)
        DocumentService.update_by_id(doc_id, {column: tags})

        # Get tenant_id from Knowledgebase table
        doc_info = Document.select(Document, Knowledgebase.tenant_id).join(
            Knowledgebase, on=(Knowledgebase.id == Document.kb_id)
        ).where(Document.id == doc_id).first()

        if not doc_info:
            return get_data_error_result(message="Document not found!")

        tenant_id = doc_info.knowledgebase.tenant_id
        kb_id = doc_info.kb_id

        # Get existing metadata first (outside try blocks for scope)
        existing_meta = DocMetadataService.get_document_metadata(doc_id)
        old_tags = existing_meta.get(column, [])

        # Update document metadata in ES/Infinity.
        #
        # 修复祖传 bug（同 update_ext 注释）：
        # - meta_fields mapping 是 type=object（见 conf/doc_meta_es_mapping.json），
        #   原来传 json.dumps() 字符串会让 bulk 请求 HTTP 200 但 items 内含 mapping
        #   error 被吞掉，结果 doc_meta 索引一直是空的；重新解析时拿不回 tags
        #   导致 chunk 上 tag_kwd 丢失。
        # - ESConnection.insert 的第三个参数会强行覆盖 doc 的 kb_id 字段（见
        #   rag/utils/es_conn.py:283），传空串会让 kb_id 变成 ""。
        try:
            # Get tenant and kb information
            index_name = f"ragflow_doc_meta_{tenant_id}"

            # Update tags / customer_tags slot in metadata
            existing_meta[column] = tags

            # Save updated metadata
            # First, check if metadata index exists
            if not settings.docStoreConn.index_exist(index_name, ""):
                settings.docStoreConn.create_doc_meta_idx(index_name)

            # Prepare metadata document — meta_fields 必须是 dict，不能 json.dumps
            meta_doc = {
                "id": doc_id,
                "kb_id": kb_id,
                "meta_fields": existing_meta,
            }

            # Upsert the metadata；第三个参数传真实 kb_id，不传空串
            insert_errs = settings.docStoreConn.insert([meta_doc], index_name, kb_id)
            if insert_errs:
                logging.error(f"DocMeta upsert returned errors for doc {doc_id}: {insert_errs}")
        except Exception as meta_e:
            logging.error(f"Failed to update document metadata for doc {doc_id}: {meta_e}")

        # Update chunk_field (tag_kwd / customer_tag_kwd) in document chunks
        es_updated = False
        try:
            index_name = search.index_name(tenant_id)
            logging.info(f"Updating chunk {chunk_field} for doc {doc_id}, index={index_name}, kb_id={kb_id}, tags={tags}")
            result = settings.docStoreConn.update(
                {"doc_id": doc_id, "kb_id": kb_id},  # condition includes kb_id for safety
                {chunk_field: tags},
                index_name,
                kb_id
            )
            logging.info(f"Update chunk {chunk_field} result: {result}")
            es_updated = True
        except Exception as chunk_e:
            logging.error(f"Failed to update chunk {chunk_field} for doc {doc_id}: {chunk_e}")

        # ES 更新成功后回写 Milvus（best-effort，失败只 log，不影响 API 响应）
        if es_updated:
            submit_milvus_tag_sync(tenant_id, kb_id, [doc_id])

        return get_json_result(data=True)
    except Exception as e:
        return server_error_response(e)


@manager.route("/bulk_update_tags", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_ids")
async def bulk_update_tags():
    """
    Bulk update tags / customer_tags for multiple documents.
    Request JSON:
        {
            "doc_ids": ["doc_id_1", "doc_id_2", ...],
            "field": "tags" | "customer_tags",       // optional, default "tags"
            "tags": ["tag1", "tag2", ...],  // tags to set (replace existing)
            "add_tags": ["tag3"],  // optional: tags to add
            "remove_tags": ["tag4"]  // optional: tags to remove
        }
    旧 caller 不传 field 时按 tags 走，向后兼容。
    """
    req = await get_request_json()
    doc_ids = req["doc_ids"]
    tags = req.get("tags")
    add_tags = req.get("add_tags", [])
    remove_tags = req.get("remove_tags", [])
    field = req.get("field", "tags")
    resolved = _resolve_tag_field(field)
    if not resolved:
        return get_json_result(data=False,
                               message="field must be 'tags' or 'customer_tags'.",
                               code=RetCode.ARGUMENT_ERROR)
    column, chunk_field = resolved

    # Check if tags is provided (set mode) or add/remove mode
    set_mode = tags is not None

    # Must provide at least one operation
    if not set_mode and not add_tags and not remove_tags:
        return get_json_result(data=False, message="At least one of 'tags', 'add_tags', or 'remove_tags' must be provided.", code=RetCode.ARGUMENT_ERROR)

    # Warn if set mode is combined with add/remove (set mode takes precedence)
    if set_mode and (add_tags or remove_tags):
        add_tags = []
        remove_tags = []

    if not isinstance(doc_ids, list) or len(doc_ids) == 0:
        return get_json_result(data=False, message="doc_ids must be a non-empty array.", code=RetCode.ARGUMENT_ERROR)
    if len(doc_ids) > MAX_BULK_DOC_IDS:
        return get_json_result(
            data=False,
            message=f"doc_ids exceeds bulk limit (max {MAX_BULK_DOC_IDS} per request).",
            code=RetCode.ARGUMENT_ERROR,
        )

    if set_mode and (not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags)):
        return get_json_result(data=False, message="Tags must be an array of strings.", code=RetCode.ARGUMENT_ERROR)

    if add_tags and (not isinstance(add_tags, list) or not all(isinstance(tag, str) for tag in add_tags)):
        return get_json_result(data=False, message="add_tags must be an array of strings.", code=RetCode.ARGUMENT_ERROR)

    if remove_tags and (not isinstance(remove_tags, list) or not all(isinstance(tag, str) for tag in remove_tags)):
        return get_json_result(data=False, message="remove_tags must be an array of strings.", code=RetCode.ARGUMENT_ERROR)

    # Check authorization for all documents
    for doc_id in doc_ids:
        if not DocumentService.accessible(doc_id, current_user.id):
            return get_json_result(data=False, message=f"No authorization for document {doc_id}.", code=RetCode.AUTHENTICATION_ERROR)

    try:
        updated_count = 0
        # 收集 ES 成功更新的 doc，按 (tenant_id, kb_id) 分组，循环结束统一同步 Milvus，
        # 避免同 KB 内多个 doc 触发多次 sync_chunks_to_milvus 全量 scroll。
        from collections import defaultdict
        milvus_sync_buckets: "dict[tuple[str, str], list[str]]" = defaultdict(list)

        for doc_id in doc_ids:
            e, doc = DocumentService.get_by_id(doc_id)
            if not e:
                continue  # Skip non-existent documents

            current_tags = getattr(doc, column, None) or []

            if set_mode:
                # Replace all tags
                new_tags = list(tags)
            else:
                # Add/remove mode: remove first, then add (order matters for catalog tag replacement)
                new_tags = list(current_tags)
                if remove_tags:
                    new_tags = [t for t in new_tags if t not in remove_tags]
                if add_tags:
                    for tag in add_tags:
                        if tag not in new_tags:
                            new_tags.append(tag)

            # Update MySQL column (tags / customer_tags)
            DocumentService.update_by_id(doc_id, {column: new_tags})

            # Get tenant_id and kb_id from Knowledgebase table
            doc_info = Document.select(Document, Knowledgebase.tenant_id, Knowledgebase.id.alias("kb_id")).join(
                Knowledgebase, on=(Knowledgebase.id == Document.kb_id)
            ).where(Document.id == doc_id).first()

            if not doc_info:
                continue  # Skip non-existent documents

            tenant_id = doc_info.knowledgebase.tenant_id
            kb_id = doc_info.kb_id

            # Get existing metadata first (outside try blocks for scope)
            existing_meta = DocMetadataService.get_document_metadata(doc_id)
            old_tags = existing_meta.get(column, [])

            # Update document metadata in ES/Infinity（修复同 update_tags：meta_fields
            # 必须是 dict 不能是字符串；insert 第三个参数会被覆盖到 kb_id 字段，
            # 传空串会污染 kb_id）。
            try:
                # Get tenant and kb information
                index_name = f"ragflow_doc_meta_{tenant_id}"

                # Update tags / customer_tags slot in metadata
                existing_meta[column] = new_tags

                # Save updated metadata
                # First, check if metadata index exists
                if not settings.docStoreConn.index_exist(index_name, ""):
                    settings.docStoreConn.create_doc_meta_idx(index_name)

                # Prepare metadata document — meta_fields 必须是 dict
                meta_doc = {
                    "id": doc_id,
                    "kb_id": kb_id,
                    "meta_fields": existing_meta,
                }

                # Upsert the metadata；第三个参数传真实 kb_id
                insert_errs = settings.docStoreConn.insert([meta_doc], index_name, kb_id)
                if insert_errs:
                    logging.error(f"DocMeta upsert returned errors for doc {doc_id}: {insert_errs}")
            except Exception as meta_e:
                logging.error(f"Failed to update document metadata for doc {doc_id}: {meta_e}")

            # Update chunk_field (tag_kwd / customer_tag_kwd) in document chunks
            chunk_es_updated = False
            try:
                index_name = search.index_name(tenant_id)
                settings.docStoreConn.update(
                    {"doc_id": doc_id, "kb_id": kb_id},  # condition includes kb_id for safety
                    {chunk_field: new_tags},
                    index_name,
                    kb_id
                )
                chunk_es_updated = True
            except Exception as chunk_e:
                logging.error(f"Failed to update chunk {chunk_field} for doc {doc_id}: {chunk_e}")

            if chunk_es_updated:
                milvus_sync_buckets[(tenant_id, kb_id)].append(doc_id)

            updated_count += 1

        # 循环结束后批量异步提交 Milvus 同步（按 tenant/kb 分组），fire-and-forget
        # 不阻塞 API 响应；单次大批量更新（如 /batch-catalog 移 50 个文档）→ 1 个
        # bucket → 1 个后台任务，不会把池子打爆。
        for (tenant_id, kb_id), grouped_doc_ids in milvus_sync_buckets.items():
            submit_milvus_tag_sync(tenant_id, kb_id, grouped_doc_ids)

        return get_json_result(data={"updated_count": updated_count})
    except Exception as e:
        return server_error_response(e)


@manager.route("/update_ext", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_id")
async def update_ext():
    """Update the free-form extension JSON/text on a single document.

    Mirrors update_tags but for the ext_json column (LONGTEXT) and the chunk
    ext_tks field. Overwrite-only — pass an empty string to clear.
    """
    req = await get_request_json()
    doc_id = req["doc_id"]
    ext_json = req.get("ext_json", "")
    if ext_json is None:
        ext_json = ""
    if not isinstance(ext_json, str):
        return get_json_result(data=False, message="ext_json must be a string.", code=RetCode.ARGUMENT_ERROR)
    if len(ext_json.encode("utf-8")) > MAX_EXT_JSON_BYTES:
        return get_json_result(
            data=False,
            message=f"ext_json too large (max {MAX_EXT_JSON_BYTES} bytes).",
            code=RetCode.ARGUMENT_ERROR,
        )
    if not DocumentService.accessible(doc_id, current_user.id):
        return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)
    try:
        e, doc = DocumentService.get_by_id(doc_id)
        if not e:
            return get_data_error_result(message="Document not found!")

        # 1. Update MySQL ext_json
        DocumentService.update_by_id(doc_id, {"ext_json": ext_json})

        # Get tenant_id / kb_id
        doc_info = Document.select(Document, Knowledgebase.tenant_id).join(
            Knowledgebase, on=(Knowledgebase.id == Document.kb_id)
        ).where(Document.id == doc_id).first()
        if not doc_info:
            return get_data_error_result(message="Document not found!")
        tenant_id = doc_info.knowledgebase.tenant_id
        kb_id = doc_info.kb_id

        # 2. Update DocMetadata (meta_fields.ext_json) so that re-parse picks it up.
        #
        # 关键点：
        # - meta_fields 在 ESConnection.create_doc_meta_idx 建出来的索引里 mapping
        #   是 type=object（见 conf/doc_meta_es_mapping.json）。直接传 dict 才能写入；
        #   原版 update_tags 里写的 json.dumps(...) 实际上会让 ES bulk 报 mapping 错误
        #   把整条 doc 拒掉（HTTP 200 但 items 内含 error），所以 doc_meta 索引一直是空的。
        # - ESConnection.insert(docs, index, knowledgebase_id) 会把每条 doc 的 kb_id
        #   字段强行覆盖成第三个参数（见 rag/utils/es_conn.py:283）。所以必须把真实
        #   kb_id 作为第三个参数传，不能传空串。
        try:
            existing_meta = DocMetadataService.get_document_metadata(doc_id) or {}
            existing_meta["ext_json"] = ext_json
            meta_index_name = f"ragflow_doc_meta_{tenant_id}"
            if not settings.docStoreConn.index_exist(meta_index_name, ""):
                settings.docStoreConn.create_doc_meta_idx(meta_index_name)
            meta_doc = {
                "id": doc_id,
                "kb_id": kb_id,
                "meta_fields": existing_meta,  # dict, NOT json.dumps()
            }
            insert_errs = settings.docStoreConn.insert([meta_doc], meta_index_name, kb_id)
            if insert_errs:
                logging.error(f"DocMeta upsert returned errors for doc {doc_id}: {insert_errs}")
        except Exception as meta_e:
            logging.error(f"Failed to update document metadata ext_json for doc {doc_id}: {meta_e}")

        # 3. Update chunk ext_tks
        es_updated = False
        try:
            index_name = search.index_name(tenant_id)
            logging.info(f"Updating chunk ext_tks for doc {doc_id}, index={index_name}, kb_id={kb_id}, len={len(ext_json)}")
            settings.docStoreConn.update(
                {"doc_id": doc_id, "kb_id": kb_id},
                {"ext_tks": ext_json},
                index_name,
                kb_id,
            )
            es_updated = True
        except Exception as chunk_e:
            logging.error(f"Failed to update chunk ext_tks for doc {doc_id}: {chunk_e}")

        # 4. Async Milvus sync (fire-and-forget)
        if es_updated:
            submit_milvus_ext_sync(tenant_id, kb_id, [doc_id])

        return get_json_result(data=True)
    except Exception as e:
        return server_error_response(e)


@manager.route("/bulk_update_ext", methods=["POST"])  # noqa: F821
@login_required
@validate_request("doc_ids")
async def bulk_update_ext():
    """Bulk overwrite ext_json on multiple documents.

    Request JSON:
        {
            "doc_ids": ["doc_id_1", "doc_id_2", ...],
            "ext_json": "<free-form text/JSON>"  // overwrite-only
        }
    """
    req = await get_request_json()
    doc_ids = req["doc_ids"]
    ext_json = req.get("ext_json", "")
    if ext_json is None:
        ext_json = ""
    if not isinstance(ext_json, str):
        return get_json_result(data=False, message="ext_json must be a string.", code=RetCode.ARGUMENT_ERROR)
    if len(ext_json.encode("utf-8")) > MAX_EXT_JSON_BYTES:
        return get_json_result(
            data=False,
            message=f"ext_json too large (max {MAX_EXT_JSON_BYTES} bytes).",
            code=RetCode.ARGUMENT_ERROR,
        )
    if not isinstance(doc_ids, list) or len(doc_ids) == 0:
        return get_json_result(data=False, message="doc_ids must be a non-empty array.", code=RetCode.ARGUMENT_ERROR)
    if len(doc_ids) > MAX_BULK_DOC_IDS:
        return get_json_result(
            data=False,
            message=f"doc_ids exceeds bulk limit (max {MAX_BULK_DOC_IDS} per request).",
            code=RetCode.ARGUMENT_ERROR,
        )

    for doc_id in doc_ids:
        if not DocumentService.accessible(doc_id, current_user.id):
            return get_json_result(data=False, message=f"No authorization for document {doc_id}.", code=RetCode.AUTHENTICATION_ERROR)

    try:
        updated_count = 0
        from collections import defaultdict
        milvus_sync_buckets: "dict[tuple[str, str], list[str]]" = defaultdict(list)

        for doc_id in doc_ids:
            e, doc = DocumentService.get_by_id(doc_id)
            if not e:
                continue

            DocumentService.update_by_id(doc_id, {"ext_json": ext_json})

            doc_info = Document.select(Document, Knowledgebase.tenant_id, Knowledgebase.id.alias("kb_id")).join(
                Knowledgebase, on=(Knowledgebase.id == Document.kb_id)
            ).where(Document.id == doc_id).first()
            if not doc_info:
                continue
            tenant_id = doc_info.knowledgebase.tenant_id
            kb_id = doc_info.kb_id

            # 同 update_ext 的注释：meta_fields 必须是 dict 不能是字符串；
            # insert 第三个参数会被覆盖到 kb_id 字段，所以传真实 kb_id。
            try:
                existing_meta = DocMetadataService.get_document_metadata(doc_id) or {}
                existing_meta["ext_json"] = ext_json
                meta_index_name = f"ragflow_doc_meta_{tenant_id}"
                if not settings.docStoreConn.index_exist(meta_index_name, ""):
                    settings.docStoreConn.create_doc_meta_idx(meta_index_name)
                meta_doc = {
                    "id": doc_id,
                    "kb_id": kb_id,
                    "meta_fields": existing_meta,  # dict, NOT json.dumps()
                }
                insert_errs = settings.docStoreConn.insert([meta_doc], meta_index_name, kb_id)
                if insert_errs:
                    logging.error(f"DocMeta upsert returned errors for doc {doc_id}: {insert_errs}")
            except Exception as meta_e:
                logging.error(f"Failed to update doc metadata ext_json for doc {doc_id}: {meta_e}")

            chunk_es_updated = False
            try:
                index_name = search.index_name(tenant_id)
                settings.docStoreConn.update(
                    {"doc_id": doc_id, "kb_id": kb_id},
                    {"ext_tks": ext_json},
                    index_name,
                    kb_id,
                )
                chunk_es_updated = True
            except Exception as chunk_e:
                logging.error(f"Failed to update chunk ext_tks for doc {doc_id}: {chunk_e}")

            if chunk_es_updated:
                milvus_sync_buckets[(tenant_id, kb_id)].append(doc_id)

            updated_count += 1

        for (tenant_id, kb_id), grouped_doc_ids in milvus_sync_buckets.items():
            submit_milvus_ext_sync(tenant_id, kb_id, grouped_doc_ids)

        return get_json_result(data={"updated_count": updated_count})
    except Exception as e:
        return server_error_response(e)


@manager.route("/upload_info", methods=["POST"])  # noqa: F821
async def upload_info():
    files = await request.files
    file = files['file'] if files and files.get("file") else None
    try:
        return get_json_result(data=FileService.upload_info(current_user.id, file, request.args.get("url")))
    except Exception as e:
        return  server_error_response(e)


# ───────────────── qh-fork(2026-05-16): 批量解析编排器 ─────────────────
# 设计:
#   - 一键解析指定状态 (PENDING/FAIL/CANCEL) 的 doc, 按 batch_size 分组排队
#   - 全局只允许 1 个 KB 在跑, 其它 KB 进等待队列
#   - 实际推进由 task_executor 的 bulk_parse_orchestrator 异步驱动
#   - 详见 api/db/services/bulk_parse_service.py 文档


# qh-fork: 按状态批量拉全 KB doc 时的硬上限 (防内存爆 + UI 进度条不卡)
MAX_BULK_BY_STATUS = 50000

# /bulk_parse/start 允许的状态值 (PENDING / CANCEL / FAIL — 注意没有 RUNNING/DONE)
_BULK_VALID_STATUSES = {TaskStatus.UNSTART.value, TaskStatus.CANCEL.value, TaskStatus.FAIL.value}


@manager.route("/bulk_parse/preview", methods=["POST"])  # noqa: F821
@login_required
@validate_request("kb_id")
async def bulk_parse_preview():
    """
    qh-fork(2026-05-16): KB 内文档按 run 状态的真实计数, 给批量解析 Dialog 用。

    body: { kb_id }
    返回: {
        counts: {"0": PENDING_n, "1": RUNNING_n, "2": CANCEL_n, "3": DONE_n, "4": FAIL_n}
    }
    """
    req = await get_request_json()
    kb_id = req["kb_id"]
    uid = current_user.id
    try:
        e, kb = KnowledgebaseService.get_by_id(kb_id)
        if not e:
            return get_data_error_result(message="Can't find this dataset!")
        if not check_kb_team_permission(kb, uid):
            return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

        def _count_sync():
            from peewee import fn
            rows = (
                DocumentService.model
                .select(DocumentService.model.run, fn.COUNT(DocumentService.model.id).alias("cnt"))
                .where(DocumentService.model.kb_id == kb_id)
                .group_by(DocumentService.model.run)
                .dicts()
            )
            return {str(r["run"]): r["cnt"] for r in rows}

        counts = await thread_pool_exec(_count_sync)
        return get_json_result(data={"counts": counts})
    except Exception as e:
        return server_error_response(e)


@manager.route("/bulk_parse/start", methods=["POST"])  # noqa: F821
@login_required
@validate_request("kb_id")
async def bulk_parse_start():
    """
    body 二选一:
      - { kb_id, statuses: ["0","2","4"], batch_size }   # 推荐: 按状态拉全 KB
      - { kb_id, doc_ids: [...], batch_size }            # 兼容: 调用方自己给 doc 列表 (≤1000)
    返回: 完整 job state dict (前端轮询用)
    """
    req = await get_request_json()
    kb_id = req["kb_id"]
    doc_ids = req.get("doc_ids")
    statuses = req.get("statuses")
    batch_size = int(req.get("batch_size", 10))
    uid = current_user.id

    if not doc_ids and not statuses:
        return get_data_error_result(message="doc_ids 或 statuses 二选一, 都不传非法")
    if doc_ids and statuses:
        return get_data_error_result(message="doc_ids 与 statuses 二选一, 不能同时传")

    try:
        # KB 级权限先 check
        e, kb = KnowledgebaseService.get_by_id(kb_id)
        if not e:
            return get_data_error_result(message="Can't find this dataset!")
        if not check_kb_team_permission(kb, uid):
            return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)

        eligible_ids = []
        skipped_running = 0
        skipped_done = 0

        if statuses:
            # ── 模式 A: 按状态拉全 KB (推荐, 支持 17000+ doc) ──
            statuses_set = set(str(s) for s in statuses) & _BULK_VALID_STATUSES
            if not statuses_set:
                return get_data_error_result(
                    message=f"statuses 必须是 PENDING/CANCEL/FAIL 子集, 当前: {statuses}"
                )

            def _query_by_status_sync():
                rows = list(
                    DocumentService.model
                    .select(DocumentService.model.id)
                    .where(
                        DocumentService.model.kb_id == kb_id,
                        DocumentService.model.run.in_(list(statuses_set)),
                    )
                    .limit(MAX_BULK_BY_STATUS)
                )
                return [r.id for r in rows]

            eligible_ids = await thread_pool_exec(_query_by_status_sync)
            if len(eligible_ids) >= MAX_BULK_BY_STATUS:
                logging.warning(
                    f"[bulk_parse/start] kb={kb_id} statuses={statuses_set} hit limit {MAX_BULK_BY_STATUS}"
                )
        else:
            # ── 模式 B: 调用方给定 doc_ids (≤1000) ──
            if len(doc_ids) > MAX_BULK_DOC_IDS:
                return get_data_error_result(message=f"单次最多 {MAX_BULK_DOC_IDS} 个 doc")
            docs_in_kb = list(DocumentService.model.select().where(
                DocumentService.model.id.in_(doc_ids),
                DocumentService.model.kb_id == kb_id,
            ))
            doc_map = {d.id: d for d in docs_in_kb}
            missing = []
            for doc_id in doc_ids:
                doc = doc_map.get(doc_id)
                if not doc:
                    missing.append(doc_id)
                    continue
                run_val = str(doc.run)
                if run_val == TaskStatus.RUNNING.value:
                    skipped_running += 1
                    continue
                if run_val == TaskStatus.DONE.value:
                    skipped_done += 1
                    continue
                eligible_ids.append(doc_id)
            if missing:
                sample = ", ".join(missing[:5])
                more = f" (and {len(missing) - 5} more)" if len(missing) > 5 else ""
                return get_data_error_result(
                    message=f"以下 doc 不存在或不属于 KB {kb_id}: {sample}{more}"
                )

        if not eligible_ids:
            extra = ""
            if skipped_running or skipped_done:
                extra = f" (跳过 {skipped_running} RUNNING + {skipped_done} DONE)"
            return get_data_error_result(message=f"没有可批量解析的 doc{extra}")

        job = bulk_parse_service.create_job(kb_id, eligible_ids, batch_size, uid)
        return get_json_result(data={
            "job": job,
            "skipped_running": skipped_running,
            "skipped_done": skipped_done,
            "selected_total": len(eligible_ids),
        })
    except (ValueError, RuntimeError) as e:
        return get_data_error_result(message=str(e))
    except Exception as e:
        return server_error_response(e)


@manager.route("/bulk_parse/stop", methods=["POST"])  # noqa: F821
@login_required
@validate_request("kb_id")
async def bulk_parse_stop():
    """
    body: {kb_id: str, job_id?: str}
    停止 KB 的批量任务:
      - 当前批次 RUNNING doc → CANCEL (走 /run 同套逻辑)
      - 未派发批次 doc → 直接丢弃 (它们还是原状态, 没动过)
      - 释放全局活跃锁, 推进队列下一个 KB
    """
    req = await get_request_json()
    kb_id = req["kb_id"]
    job_id = req.get("job_id")
    uid = current_user.id

    try:
        result = bulk_parse_service.stop_job(kb_id, job_id)

        # 把当前批次 RUNNING doc 真 cancel (同 /run cancel 逻辑)
        cancelled_now = 0
        for doc_id in (result.get("current_batch_doc_ids") or []):
            if not DocumentService.accessible(doc_id, uid):
                continue
            e, doc = DocumentService.get_by_id(doc_id)
            if not e:
                continue
            if str(doc.run) == TaskStatus.RUNNING.value:
                def _cancel_one(_doc_id=doc_id, _doc=doc):
                    tasks = list(TaskService.query(doc_id=_doc_id))
                    has_unfinished = any((t.progress or 0) < 1 for t in tasks)
                    if has_unfinished:
                        cancel_all_task_of(_doc_id)
                    DocumentService.update_by_id(_doc_id, {"run": TaskStatus.CANCEL.value, "progress": 0})
                await thread_pool_exec(_cancel_one)
                cancelled_now += 1

        return get_json_result(data={
            "job_id": result.get("job_id"),
            "cancelled_running": cancelled_now,
            "cancelled_pending": result.get("cancelled_pending_docs", 0),
            "next_kb": result.get("next_kb"),
        })
    except Exception as e:
        return server_error_response(e)


@manager.route("/bulk_parse/cancel_all", methods=["POST"])  # noqa: F821
@login_required
async def bulk_parse_cancel_all():
    """
    qh-fork(2026-05-16): 紧急停所有 KB 的批量任务 + 清干净 redis state。

    用途: 真出事时一键灭火 (例如 orchestrator 卡死、redis 残留太多)。
    安全: 只停当前用户**有权限**的 KB, 防止误清他人 KB 的 active job。
    返回:
      - stopped: [{kb_id, job_id, cancelled_running, cancelled_pending}, ...]
      - skipped_no_permission: [kb_id, ...]  (用户无权限的, 没动)
    """
    uid = current_user.id
    stopped = []
    skipped = []
    try:
        for kb_id in bulk_parse_service.list_all_active_kbs():
            try:
                e, kb = KnowledgebaseService.get_by_id(kb_id)
                if not e or not check_kb_team_permission(kb, uid):
                    skipped.append(kb_id)
                    continue
                r = bulk_parse_service.stop_job(kb_id)
                # 当前批 RUNNING doc → CANCEL (同 /bulk_parse/stop 逻辑)
                cancelled_running = 0
                for doc_id in (r.get("current_batch_doc_ids") or []):
                    e2, doc = DocumentService.get_by_id(doc_id)
                    if e2 and str(doc.run) == TaskStatus.RUNNING.value:
                        def _cancel_one(_doc_id=doc_id):
                            tasks = list(TaskService.query(doc_id=_doc_id))
                            if any((t.progress or 0) < 1 for t in tasks):
                                cancel_all_task_of(_doc_id)
                            DocumentService.update_by_id(_doc_id, {"run": TaskStatus.CANCEL.value, "progress": 0})
                        await thread_pool_exec(_cancel_one)
                        cancelled_running += 1
                stopped.append({
                    "kb_id": kb_id,
                    "job_id": r.get("job_id"),
                    "cancelled_running": cancelled_running,
                    "cancelled_pending": r.get("cancelled_pending_docs", 0),
                })
            except Exception as e:
                logging.warning(f"[bulk_parse/cancel_all] kb={kb_id} stop failed: {e}")
        return get_json_result(data={"stopped": stopped, "skipped_no_permission": skipped})
    except Exception as e:
        return server_error_response(e)


@manager.route("/bulk_parse/status", methods=["GET"])  # noqa: F821
@login_required
async def bulk_parse_status():
    """
    query: kb_id=...
    返回当前 KB 的 active job 状态 + 全局排队信息。
    前端 10s 轮询。
    """
    kb_id = request.args.get("kb_id")
    if not kb_id:
        return get_data_error_result(message="kb_id required")
    try:
        # KB 权限 check, 防止跨 tenant 信息泄露 (status 接口虽轻, 但能探测他人 KB 解析状态)
        e, kb = KnowledgebaseService.get_by_id(kb_id)
        if not e:
            return get_data_error_result(message="Can't find this dataset!")
        if not check_kb_team_permission(kb, current_user.id):
            return get_json_result(data=False, message="No authorization.", code=RetCode.AUTHENTICATION_ERROR)
        return get_json_result(data=bulk_parse_service.get_kb_status(kb_id))
    except Exception as e:
        return server_error_response(e)
