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

import os
import time
import logging
from typing import List, Dict, Optional
from common.decorator import singleton
from common.config_utils import get_base_config

# pymilvus is optional dependency, imported dynamically only when needed
connections = None
Collection = None
FieldSchema = None
DataType = None
CollectionSchema = None
utility = None

logger = logging.getLogger(__name__)

@singleton
class MilvusConnection:
    # 连接失败后的重连节流：避免每次操作都重连导致雪崩，30 秒内只尝试一次。
    _RECONNECT_INTERVAL_SEC = 30

    def __init__(self):
        # Load Milvus configuration, environment variables take precedence over config file
        milvus_config = get_base_config("milvus", {})
        self.host = os.getenv("MILVUS_HOST", milvus_config.get("host", "localhost"))
        self.port = os.getenv("MILVUS_PORT", milvus_config.get("port", "19530"))
        # enabled 表示"配置层面是否启用 Milvus"，仅由用户配置决定，不会因为运行时连不上而被翻成 False
        self.enabled = os.getenv("MILVUS_ENABLED", str(milvus_config.get("enabled", False))).lower() == "true"
        self.collection_prefix = (
            os.getenv("MILVUS_COLLECTION_PREFIX", milvus_config.get("collection_prefix", "ragflow_")).strip()
            or "ragflow_"
        )
        self.alias = "default"

        # 进程内缓存：已经验证/补齐过某个可选字段的 collection 名集合。
        # key=field_name → set of collection names。
        # 避免每次 insert/ensure_collection 都打一次 describe + add_collection_field RPC。
        # MilvusClient 在 lazy_get_client 时建一次复用。
        self._field_ensured: Dict[str, set] = {}
        # "放弃" 缓存：老版本 Milvus（pre-2.5）不支持 AddCollectionField，
        # 反复重试只会刷错误日志。第一次失败后把 (field, collection) 记下来，后续 insert
        # 直接按"无该字段"路径走，不再打 RPC。
        self._field_unsupported: Dict[str, set] = {}
        self._client = None  # type: ignore

        # 实际连接状态。和 enabled 解耦：
        #   enabled=True + connected=False → 配置启用但当前连不上，会按节流自动重连
        #   enabled=False                  → 用户主动关闭，所有操作直接早退
        self._connected = False
        self._last_connect_attempt = 0.0

        if self.enabled:
            logger.info(f"Milvus is enabled (MILVUS_ENABLED={self.enabled}), connecting to {self.host}:{self.port}")
            # Import pymilvus dynamically
            try:
                global connections, Collection, FieldSchema, DataType, CollectionSchema, utility
                from pymilvus import connections, Collection, FieldSchema, DataType, CollectionSchema, utility
                logger.info("Successfully imported pymilvus")
                # 首次连接失败不再禁用 enabled —— 由 _ensure_connected 在后续操作时按节流重连，
                # Milvus 容器晚启动 / 临时网络抖动场景下能自动恢复，不再需要重启 ragflow 进程。
                self.connect()
            except ImportError as e:
                logger.error(f"Failed to import pymilvus: {e}, Milvus feature will be disabled")
                logger.error("To enable Milvus support, please install it with: pip install pymilvus>=2.4.0")
                # 缺依赖是不可恢复错误，确实需要禁用
                self.enabled = False
            except Exception as e:
                logger.error(f"Unexpected error during Milvus initialization: {e}", exc_info=True)
                # 这里是 import 之外的初始化异常，保持连接失败语义（不关 enabled，留给 _ensure_connected 重试）
        else:
            logger.info("Milvus is disabled (MILVUS_ENABLED=false), skipping connection")

    def connect(self) -> None:
        """Connect to Milvus server. 连接结果反映在 self._connected，不再翻动 self.enabled。"""
        if not self.enabled:
            return

        self._last_connect_attempt = time.time()
        try:
            if connections.has_connection(self.alias):
                connections.disconnect(self.alias)

            connections.connect(
                alias=self.alias,
                host=self.host,
                port=self.port
            )
            self._connected = True
            logger.info(f"Successfully connected to Milvus at {self.host}:{self.port}")
        except Exception as e:
            self._connected = False
            logger.error(f"Failed to connect to Milvus at {self.host}:{self.port}: {e}", exc_info=True)

    def _ensure_connected(self) -> bool:
        """
        惰性连接 + 节流重连：
        - enabled=False           → 直接 False（用户配置层面就关了）
        - 已 connected           → True
        - 距上次尝试 < 30s       → 继续返回 False（避免每次操作都打 Milvus，引发雪崩日志）
        - 否则尝试 connect 一次   → 返回最新状态
        所有公开操作进入时都先调一次本方法，Milvus 后启动 / 临时不可达时能自愈。
        """
        if not self.enabled:
            return False
        if self._connected:
            return True
        now = time.time()
        if now - self._last_connect_attempt < self._RECONNECT_INTERVAL_SEC:
            return False
        logger.info(f"Milvus disconnected, attempting reconnect to {self.host}:{self.port}")
        self.connect()
        return self._connected

    def _get_collection_name(self, tenant_id: str, vector_dim: int) -> str:
        """
        Get Milvus collection name for a (tenant, dim) pair.
        Each embedding dimension gets its own collection so one tenant can mix
        multiple embedding models (e.g. q_1024_vec and q_768_vec from different KBs).
        """
        return f"{self.collection_prefix}{tenant_id}_d{vector_dim}"

    def _get_tenant_prefixes(self, tenant_id: str) -> List[str]:
        """
        Return all accepted prefixes for this tenant.
        - Primary: configurable MILVUS_COLLECTION_PREFIX
        - Legacy: hardcoded ragflow_ used by old deployments
        """
        primary = f"{self.collection_prefix}{tenant_id}"
        legacy = f"ragflow_{tenant_id}"
        return [primary] if primary == legacy else [primary, legacy]

    def _list_tenant_collections(self, tenant_id: str) -> List[str]:
        """
        List all Milvus collections belonging to this tenant.
        Matches:
        - configured `{prefix}{tenant}_d{dim}` and `{prefix}{tenant}`
        - legacy `ragflow_{tenant}_d{dim}` and `ragflow_{tenant}`
        so delete/drop operations cover data written before prefix or dim naming changes.
        """
        if not self._ensure_connected():
            return []
        prefixes = self._get_tenant_prefixes(tenant_id)
        try:
            all_cols = utility.list_collections(using=self.alias)
        except Exception as e:
            logger.error(f"Failed to list collections: {e}", exc_info=True)
            return []
        result = []
        for name in all_cols:
            for prefix in prefixes:
                if name == prefix:
                    result.append(name)
                    break
                suffix = name[len(prefix):] if name.startswith(prefix) else ""
                # match only `_d<digits>` suffix, not other tenants that share a prefix
                if suffix.startswith("_d") and suffix[2:].isdigit():
                    result.append(name)
                    break
        return result

    @staticmethod
    def _escape_string(value: str) -> str:
        """Escape special characters in string for Milvus expression"""
        return value.replace('"', '\\"')

    def _get_client(self):
        """Lazy MilvusClient (pymilvus 2.5+ schema mutation API)，与 connections.connect 同 host/port。"""
        if self._client is not None:
            return self._client
        try:
            from pymilvus import MilvusClient
            uri = f"http://{self.host}:{self.port}"
            self._client = MilvusClient(uri=uri)
            return self._client
        except Exception as e:
            logger.warning(f"_get_client: build MilvusClient failed (non-fatal, ext_field auto-upgrade disabled): {e}")
            return None

    def _optional_field_specs(self) -> List[Dict]:
        """老 collection 在线扩字段的统一定义。

        每加一个新字段，**只在这里加一项**即可，下面所有方法
        （`_ensure_field_on_collection` / `_ensure_all_optional_fields_on_collection`
        / `ensure_optional_fields` / `ensure_collection`）自动覆盖到。

        每条 spec 字段：
        - ``name``       : 字段名
        - ``add_kwargs`` : 传给 ``MilvusClient.add_collection_field`` 的 kwargs
                          （**不含** collection_name / field_name；data_type 与
                          element_type 在此填入）
        - ``index_params``: 字段建标量索引的参数；None / 缺省表示不建
        - ``log_label``  : 日志前缀，便于 grep
        """
        return [
            {
                "name": "ext_json",
                "add_kwargs": {
                    # Milvus 要求给已有 collection 加字段时必须 nullable=True 或带 default_value，
                    # 因为存量行没法回填。两个都给：旧行读到 default_value=""，新写入正常覆盖。
                    "data_type": DataType.VARCHAR,
                    "nullable": True,
                    "default_value": "",
                    "max_length": 65535,
                },
                "index_params": {"index_type": "INVERTED"},
                "log_label": "ext_field upgrade",
            },
            {
                "name": "customer_tag_kwd",
                "add_kwargs": {
                    # ARRAY 字段加到老 collection 必须 nullable=True；存量行无法回填默认值，
                    # ARRAY 类型在 Milvus 2.5 add_collection_field 上 default_value 支持不稳定，
                    # 仅靠 nullable=True 让旧行读到 None；新写入会带满数组。
                    "data_type": DataType.ARRAY,
                    "element_type": DataType.VARCHAR,
                    "max_capacity": 50,
                    "max_length": 128,
                    "nullable": True,
                },
                "index_params": {"index_type": "INVERTED"},
                "log_label": "customer_tag_field upgrade",
            },
        ]

    def _ensure_field_on_collection(self, collection: "Collection", spec: Dict) -> bool:
        """对单个已存在的 collection 做幂等"补字段"。

        - 已带字段（schema 含 ``spec['name']``）→ 缓存后 True 早退
        - 不带字段 → 调 MilvusClient.add_collection_field (Milvus 2.5+) 加上，
          再 best-effort 建索引（如果 spec 给了 index_params）；成功后入缓存
        - 任何步骤失败都只 log warn，**绝不抛错**：调用方继续按"无该字段"路径走
          （insert() 的向后兼容分支会自动跳过该字段，写入仍成功）

        返回值：True 表示 collection 现在保证有该字段，False 表示没有
        （插入端会按缺字段路径走，不影响 ES 主路径）。
        """
        field_name = spec["name"]
        label = spec.get("log_label", f"{field_name} upgrade")
        ensured = self._field_ensured.setdefault(field_name, set())
        unsupported = self._field_unsupported.setdefault(field_name, set())
        try:
            if collection.name in ensured:
                return True
            if collection.name in unsupported:
                # 已知本进程内此 collection 所在的 Milvus 服务端不支持在线扩字段，
                # 不再 RPC，直接走"无该字段"路径
                return False
            schema_field_names = {f.name for f in collection.schema.fields}
            if field_name in schema_field_names:
                ensured.add(collection.name)
                return True

            client = self._get_client()
            if client is None:
                return False

            try:
                client.add_collection_field(
                    collection_name=collection.name,
                    field_name=field_name,
                    **spec["add_kwargs"],
                )
            except Exception as ae:
                # Milvus <2.5 没实现 AddCollectionField，会回 UNIMPLEMENTED；
                # 任何其它写入失败也算"这台 Milvus 暂时不能在线升级"。
                # 入"放弃缓存"避免下一次保存又来一遍。
                msg = str(ae)
                if "UNIMPLEMENTED" in msg or "AddCollectionField" in msg:
                    logger.warning(
                        f"[{label}] {collection.name}: Milvus server too old for "
                        f"AddCollectionField (need ≥2.5). Falling back to 'no {field_name}' "
                        f"write path. To enable: drop & resync this collection."
                    )
                else:
                    logger.warning(
                        f"[{label}] {collection.name}: add_collection_field failed "
                        f"(non-fatal, insert will skip {field_name}): {ae}"
                    )
                unsupported.add(collection.name)
                return False
            logger.info(f"[{label}] {collection.name}: added {field_name}")

            # 顺手建标量索引（best-effort，失败不阻塞主流程）
            index_params = spec.get("index_params")
            if index_params:
                try:
                    # 重新加载 collection 让本进程后续读到新字段
                    collection = Collection(collection.name, using=self.alias)
                    existing = {idx.field_name for idx in collection.indexes}
                    if field_name not in existing:
                        try:
                            collection.release()
                        except Exception:
                            pass
                        collection.create_index(field_name, index_params)
                        try:
                            collection.load()
                        except Exception:
                            pass
                        logger.info(f"[{label}] {collection.name}: created index on {field_name}")
                except Exception as ie:
                    logger.warning(f"[{label}] {collection.name}: index create failed (non-fatal): {ie}")

            ensured.add(collection.name)
            return True
        except Exception as e:
            logger.warning(
                f"[{label}] {collection.name}: unexpected failure (non-fatal, "
                f"insert will skip {field_name}): {e}"
            )
            unsupported.add(collection.name)
            return False

    def _ensure_all_optional_fields_on_collection(self, collection: "Collection") -> Dict[str, bool]:
        """对单 collection 把 _optional_field_specs 列出的所有字段一次性补齐。

        返回 ``{field_name: success_bool}``。任意一个 success → ensure_collection
        需要重新构造 Collection 让 schema 缓存失效。
        """
        out: Dict[str, bool] = {}
        for spec in self._optional_field_specs():
            out[spec["name"]] = self._ensure_field_on_collection(collection, spec)
        return out

    # ── Backward-compat thin shim ──────────────────────────────────────────
    # 旧调用入口保留，内部转发到通用版。其它代码引用 _ensure_ext_field_on_collection
    # 仍可用，新代码请直接用 _ensure_field_on_collection / _ensure_all_optional_fields_on_collection。
    def _ensure_ext_field_on_collection(self, collection: "Collection") -> bool:
        spec = next((s for s in self._optional_field_specs() if s["name"] == "ext_json"), None)
        if spec is None:
            return False
        return self._ensure_field_on_collection(collection, spec)

    def ensure_optional_fields(self, tenant_id: str) -> Dict[str, Dict[str, str]]:
        """对指定租户下**所有** collection 把所有可选字段（ext_json / customer_tag_kwd / ...）
        一次性幂等补齐。

        - 给 ``/api/v1/milvus/sync``、``submit_milvus_*_sync`` 这类管理面入口用，
          一次扫整个租户。``ensure_collection`` 自带单 collection 的补齐，hot path
          不需要再调本方法。
        - 返回 ``{collection_name: {field_name: status}}``：
          - ``"present"``    : schema 里已存在
          - ``"added"``      : 本次 add_collection_field 成功
          - ``"unsupported"``: 本进程缓存为不支持（Milvus <2.5 等）
          - ``"failed"``     : 异常 / 加失败（不抛错，调用方按缺字段处理即可）
        """
        if not self._ensure_connected():
            return {}
        out: Dict[str, Dict[str, str]] = {}
        specs = self._optional_field_specs()
        for name in self._list_tenant_collections(tenant_id):
            col_status: Dict[str, str] = {}
            try:
                col = Collection(name, using=self.alias)
                existing_fields = {f.name for f in col.schema.fields}
            except Exception as e:
                logger.error(f"[ensure_optional_fields] {name}: load failed: {e}", exc_info=True)
                for spec in specs:
                    col_status[spec["name"]] = "failed"
                out[name] = col_status
                continue

            for spec in specs:
                field = spec["name"]
                ensured = self._field_ensured.setdefault(field, set())
                unsupported = self._field_unsupported.setdefault(field, set())
                try:
                    if field in existing_fields:
                        col_status[field] = "present"
                        ensured.add(name)
                        continue
                    # 缓存命中"已升级过但 schema 里没看到"几乎不可能（重连/进程重启会清缓存），
                    # 仍按 unsupported 走更安全；命中 unsupported 的直接报状态不再 RPC。
                    if name in unsupported:
                        col_status[field] = "unsupported"
                        continue
                    ok = self._ensure_field_on_collection(col, spec)
                    col_status[field] = "added" if ok else "unsupported"
                except Exception as e:
                    logger.error(f"[ensure_optional_fields] {name}/{field}: {e}", exc_info=True)
                    col_status[field] = "failed"
            out[name] = col_status
        return out

    def ensure_ext_field(self, tenant_id: str) -> Dict[str, str]:
        """Backward-compat 包装：仅返回 ext_json 的 per-collection 状态。

        新代码请改用 :meth:`ensure_optional_fields`，可一次拿全部可选字段的状态。
        """
        full = self.ensure_optional_fields(tenant_id)
        return {col: per_field.get("ext_json", "failed") for col, per_field in full.items()}

    def ensure_collection(self, tenant_id: str, vector_dim: int) -> Optional[Collection]:
        """
        Ensure collection exists for (tenant, vector_dim), create if not present.
        One collection per (tenant, dim) — so a tenant can hold chunks from
        KBs using different embedding models without dim conflict.

        For pre-existing collections that lack any of the optional fields defined in
        ``_optional_field_specs`` (currently ``ext_json`` and ``customer_tag_kwd``),
        this also kicks off an idempotent in-process upgrade via
        ``_ensure_all_optional_fields_on_collection`` so users can fix老数据 just by
        hitting "保存" on the UI — no manual SQL/migrations.
        """
        if not self._ensure_connected():
            return None

        collection_name = self._get_collection_name(tenant_id, vector_dim)

        try:
            if utility.has_collection(collection_name, using=self.alias):
                col = Collection(collection_name, using=self.alias)
                # 进程内幂等：第一次 insert 时 add_collection_field，后续 hit 缓存秒过。
                # 补完字段后必须重新构造 Collection，让 schema 读到新加的字段（ext_json /
                # customer_tag_kwd）。任意一个 ensure 成功就重建一次即可。
                upgrades = self._ensure_all_optional_fields_on_collection(col)
                if any(upgrades.values()):
                    col = Collection(collection_name, using=self.alias)
                return col

            # Create collection schema
            fields = [
                FieldSchema(name="chunk_id", dtype=DataType.VARCHAR, max_length=64, is_primary=True),
                FieldSchema(name="kb_id", dtype=DataType.VARCHAR, max_length=64),
                FieldSchema(name="doc_id", dtype=DataType.VARCHAR, max_length=64),
                FieldSchema(name="tag_kwd", dtype=DataType.ARRAY, element_type=DataType.VARCHAR, max_capacity=50, max_length=128),
                # customer_tag_kwd: 客户标签（用户人工编辑），与 tag_kwd 平行
                FieldSchema(name="customer_tag_kwd", dtype=DataType.ARRAY, element_type=DataType.VARCHAR, max_capacity=50, max_length=128),
                # ext_json: free-form extension text/JSON. Milvus VARCHAR hard cap is 65535;
                # any longer content is truncated by the writer (insert()) with a WARN log.
                # MySQL (LONGTEXT) and ES (text) keep the full content untouched.
                FieldSchema(name="ext_json", dtype=DataType.VARCHAR, max_length=65535, default_value=""),
                FieldSchema(name="vector", dtype=DataType.FLOAT_VECTOR, dim=vector_dim)
            ]

            schema = CollectionSchema(fields, description=f"Collection for tenant {tenant_id} dim={vector_dim}")
            collection = Collection(name=collection_name, schema=schema, using=self.alias)

            # Create indexes
            # Vector index using HNSW with cosine similarity
            vector_index_params = {
                "metric_type": "COSINE",
                "index_type": "HNSW",
                "params": {"M": 16, "efConstruction": 256}
            }
            collection.create_index("vector", vector_index_params)

            # 标量索引：所有用于过滤的字段都要建，避免 HNSW 过滤退化
            # kb_id / doc_id：VARCHAR 等值查询（==、in），用 INVERTED（Milvus 2.4+ 通用首选）
            # tag_kwd：ARRAY<VARCHAR>，array_contains_any 过滤同样需要 INVERTED
            for field, params in self._scalar_index_params().items():
                collection.create_index(field, params)

            logger.info(f"Created collection {collection_name} with vector dimension {vector_dim}")
            return collection

        except Exception as e:
            logger.error(f"Failed to ensure collection {collection_name}: {e}", exc_info=True)
            return None

    @staticmethod
    def _scalar_index_params() -> Dict[str, Dict]:
        """需要建标量索引的字段及参数。集中定义，新建/补建共用同一份配置。"""
        return {
            "kb_id":   {"index_type": "INVERTED"},
            "doc_id":  {"index_type": "INVERTED"},
            "tag_kwd": {"index_type": "INVERTED"},
            # customer_tag_kwd 同 tag_kwd：ARRAY<VARCHAR>，array_contains_any 过滤需要 INVERTED
            "customer_tag_kwd": {"index_type": "INVERTED"},
            # ext_json: 用 LIKE / TEXT_MATCH 子串过滤需要 INVERTED；过滤命中率高时显著降低 brute-force
            "ext_json": {"index_type": "INVERTED"},
        }

    def ensure_scalar_indexes(self, tenant_id: str) -> Dict[str, List[str]]:
        """
        给本租户已有的所有 collection 补建 kb_id / doc_id / tag_kwd 标量索引。
        - 幂等：已存在的索引会被 has_index 跳过
        - 非破坏：每个 collection 处理时短暂 release，建完自动 reload
        - 返回 {collection_name: [本次新建的字段]}，空 dict 表示全已存在或无 collection
        """
        if not self._ensure_connected():
            return {}

        target = self._scalar_index_params()
        result: Dict[str, List[str]] = {}

        for name in self._list_tenant_collections(tenant_id):
            try:
                collection = Collection(name, using=self.alias)
                # 已建过的字段直接跳过（pymilvus 重复建会抛 IndexAlreadyExist）
                existing = {idx.field_name for idx in collection.indexes}
                # 同时跳过 schema 里根本没有的字段：例如老 Milvus 版本不支持
                # add_collection_field、collection 没 ext_json 字段时，建索引会抛
                # "cannot create index on non-exist field"，把整个 ensure 流程带挂。
                schema_fields = {f.name for f in collection.schema.fields}
                todo = [f for f in target if f not in existing and f in schema_fields]
                missing = [f for f in target if f not in schema_fields]
                if missing:
                    logger.debug(
                        f"[ensure_scalar_indexes] {name}: skip indexes on fields missing from schema: {missing}"
                    )
                if not todo:
                    logger.debug(f"[ensure_scalar_indexes] {name}: all applicable scalar indexes present, skip")
                    continue

                # 建索引前必须 release，否则部分 Milvus 版本会拒绝
                try:
                    collection.release()
                except Exception:
                    pass

                for field in todo:
                    try:
                        collection.create_index(field, target[field])
                        logger.info(
                            f"[ensure_scalar_indexes] {name}.{field} → {target[field]['index_type']}"
                        )
                    except Exception as fe:
                        # 单个字段建索引失败不影响其它字段；把异常吞到字段粒度
                        logger.warning(
                            f"[ensure_scalar_indexes] {name}.{field} failed (non-fatal): {fe}"
                        )

                collection.load()
                result[name] = todo
            except Exception as e:
                logger.error(f"[ensure_scalar_indexes] {name} failed: {e}", exc_info=True)

        return result

    def insert(self, tenant_id: str, chunks: List[Dict]) -> bool:
        """
        Insert chunks into Milvus
        :param tenant_id: Tenant ID
        :param chunks: List of chunk dicts, each must have:
            - id: chunk ID
            - kb_id: knowledge base ID
            - doc_id: document ID
            - tag_kwd: list of tags (optional, default empty list)
            - q_{dim}_vec: embedding vector
        :return: True if successful, False otherwise
        """
        if not chunks:
            return False
        if not self._ensure_connected():
            return False

        # Validate input parameters
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return False

        if not isinstance(chunks, list):
            logger.error("chunks parameter must be a list")
            return False

        try:
            # Extract vector field by scanning all chunks, not just the first one.
            # Caller may pass a mixed batch where the head chunk is KG/empty (no vec)
            # while subsequent chunks carry q_{dim}_vec; we must not reject the whole
            # batch based on a non-representative head.
            vector_field = None
            for c in chunks:
                for key in c.keys():
                    if key.startswith("q_") and key.endswith("_vec") \
                            and isinstance(c[key], list) and c[key]:
                        vector_field = key
                        break
                if vector_field:
                    break

            if not vector_field:
                logger.error("No vector field found in chunks")
                return False

            # Defensive: filter out chunks missing the chosen vec field or with non-list values
            valid_chunks = [
                c for c in chunks
                if vector_field in c and isinstance(c[vector_field], list) and len(c[vector_field]) > 0
            ]
            skipped = len(chunks) - len(valid_chunks)
            if skipped:
                logger.warning(
                    f"insert: skipped {skipped}/{len(chunks)} chunks missing/empty vector field '{vector_field}'"
                )
            if not valid_chunks:
                return False

            vector_dim = len(valid_chunks[0][vector_field])

            # Also filter out dim-mismatched chunks to avoid whole-batch failure
            dim_matched = [c for c in valid_chunks if len(c[vector_field]) == vector_dim]
            if len(dim_matched) != len(valid_chunks):
                logger.warning(
                    f"insert: skipped {len(valid_chunks) - len(dim_matched)} chunks with dim != {vector_dim}"
                )
            if not dim_matched:
                return False

            # Ensure collection exists
            collection = self.ensure_collection(tenant_id, vector_dim)
            if not collection:
                return False

            # Detect optional fields on this collection — older collections created before
            # subsequent migrations won't have them; in that case we skip writing so the
            # schema mismatch doesn't blow up the whole batch. Source-of-truth is ES anyway.
            schema_field_names = {f.name for f in collection.schema.fields}
            has_ext_field = "ext_json" in schema_field_names
            has_customer_tag_field = "customer_tag_kwd" in schema_field_names

            # Prepare data for insertion
            chunk_ids = []
            kb_ids = []
            doc_ids = []
            tag_kwds = []
            customer_tag_kwds = []
            ext_jsons = []
            vectors = []
            ext_truncated = 0

            EXT_JSON_MAX = 65530  # Milvus VARCHAR cap is 65535; leave 5 bytes of headroom for any encoding overhead

            for chunk in dim_matched:
                chunk_ids.append(chunk["id"])
                # Handle kb_id which may be a list
                kb_id = chunk.get("kb_id", "")
                if isinstance(kb_id, list) and kb_id:
                    kb_id = kb_id[0]
                kb_ids.append(str(kb_id))
                doc_ids.append(chunk.get("doc_id", ""))
                tag_kwds.append(chunk.get("tag_kwd", []))
                if has_customer_tag_field:
                    customer_tag_kwds.append(chunk.get("customer_tag_kwd", []) or [])
                if has_ext_field:
                    # task_executor 主路径 chunk dict 上的字段名是 ext_tks(给 ES 用),
                    # Milvus schema 字段叫 ext_json。ext_json 拿不到时回退到 ext_tks,
                    # 避免主路径写入 Milvus 时 ext_json 列空白
                    # (依赖异步 milvus_sync 补全会让用户在 Milvus 控制台看到空字段误以为丢数据)。
                    ext_val = chunk.get("ext_json") or chunk.get("ext_tks") or ""
                    if not isinstance(ext_val, str):
                        ext_val = str(ext_val)
                    if len(ext_val) > EXT_JSON_MAX:
                        ext_truncated += 1
                        ext_val = ext_val[:EXT_JSON_MAX]
                    ext_jsons.append(ext_val)
                vectors.append(chunk[vector_field])

            if ext_truncated:
                logger.warning(
                    f"insert: truncated ext_json on {ext_truncated}/{len(dim_matched)} chunks "
                    f"to {EXT_JSON_MAX} chars (Milvus VARCHAR cap). Full text remains intact in MySQL/ES."
                )

            # Upsert into Milvus (true idempotency: same chunk_id overwrites,
            # no duplicates on resync or chunk update). 列顺序必须严格匹配 schema field 顺序：
            # chunk_id, kb_id, doc_id, tag_kwd, [customer_tag_kwd], [ext_json], vector
            data = [chunk_ids, kb_ids, doc_ids, tag_kwds]
            if has_customer_tag_field:
                data.append(customer_tag_kwds)
            if has_ext_field:
                data.append(ext_jsons)
            data.append(vectors)
            collection.upsert(data)

            logger.debug(
                f"Successfully upserted {len(dim_matched)} chunks into Milvus collection "
                f"{self._get_collection_name(tenant_id, vector_dim)}"
            )
            return True

        except Exception as e:
            logger.error(f"Failed to insert chunks into Milvus: {e}", exc_info=True)
            return False

    def _delete_by_expr(self, tenant_id: str, expr: str, op_desc: str) -> int:
        """
        Run a delete expression across ALL collections belonging to the tenant
        (different embedding dims live in different collections).
        Returns the aggregated delete count. Best-effort: per-collection failures
        are logged but do not abort the others.
        """
        collections = self._list_tenant_collections(tenant_id)
        if not collections:
            logger.debug(f"{op_desc}: no tenant collections found, nothing to delete")
            return 0

        total_deleted = 0
        for name in collections:
            try:
                collection = Collection(name, using=self.alias)
                res = collection.delete(expr)
                n = res.delete_count if hasattr(res, "delete_count") else 0
                total_deleted += n
                logger.debug(f"{op_desc}: deleted {n} from {name}")
            except Exception as e:
                logger.error(f"{op_desc}: failed on {name}: {e}", exc_info=True)
        return total_deleted

    def delete_by_doc_id(self, tenant_id: str, doc_id: str) -> int:
        """Delete all chunks belonging to a document across all tenant collections."""
        if not self._ensure_connected():
            return 0
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return 0
        if not isinstance(doc_id, str) or len(doc_id.strip()) == 0:
            logger.error("Invalid doc_id parameter")
            return 0

        expr = f'doc_id == "{self._escape_string(doc_id)}"'
        return self._delete_by_expr(tenant_id, expr, f"delete_by_doc_id(doc_id={doc_id})")

    def delete_by_doc_ids(self, tenant_id: str, doc_ids: List[str]) -> int:
        """Batch delete: 一次 expression 清掉多个 doc 的全部 chunks。
        用于 chunks-POST 重跑场景: 避免 N 次单删带来的 N 倍 round-trip。
        """
        if not doc_ids:
            return 0
        if not self._ensure_connected():
            return 0
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return 0
        if not isinstance(doc_ids, list):
            logger.error("Invalid doc_ids parameter")
            return 0

        formatted_ids = ', '.join(f'"{self._escape_string(d)}"' for d in doc_ids)
        expr = f'doc_id in [{formatted_ids}]'
        return self._delete_by_expr(tenant_id, expr, f"delete_by_doc_ids(n={len(doc_ids)})")

    def delete_by_chunk_ids(self, tenant_id: str, chunk_ids: List[str]) -> int:
        """Delete chunks by IDs across all tenant collections."""
        if not chunk_ids:
            return 0
        if not self._ensure_connected():
            return 0
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return 0
        if not isinstance(chunk_ids, list) or len(chunk_ids) == 0:
            logger.error("Invalid chunk_ids parameter")
            return 0

        formatted_ids = ', '.join([f'"{self._escape_string(cid)}"' for cid in chunk_ids])
        expr = f'chunk_id in [{formatted_ids}]'
        return self._delete_by_expr(tenant_id, expr, f"delete_by_chunk_ids(n={len(chunk_ids)})")

    def delete_by_kb_id(self, tenant_id: str, kb_id: str) -> int:
        """Delete all chunks belonging to a knowledge base across all tenant collections."""
        if not self._ensure_connected():
            return 0
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return 0
        if not isinstance(kb_id, str) or len(kb_id.strip()) == 0:
            logger.error("Invalid kb_id parameter")
            return 0

        expr = f'kb_id == "{self._escape_string(kb_id)}"'
        return self._delete_by_expr(tenant_id, expr, f"delete_by_kb_id(kb_id={kb_id})")

    def cleanup_empty_legacy_collections(self, tenant_id: str) -> List[str]:
        """
        Drop the bare `{prefix}{tenant_id}` collections (no `_d{dim}` suffix) when empty.

        Why: older deployments wrote chunks straight into `{prefix}{tenant_id}`. After the
        per-dim split into `{prefix}{tenant_id}_d{dim}`, those base collections are
        stranded — they show up in verify output and confuse diff status. We only drop
        them when `num_entities == 0`; non-empty ones are kept and warned about, since
        they may hold real legacy data that needs migration first.

        Returns: list of collection names actually dropped.
        """
        if not self._ensure_connected():
            return []
        dropped: List[str] = []
        prefixes = self._get_tenant_prefixes(tenant_id)
        try:
            all_cols = utility.list_collections(using=self.alias)
        except Exception as e:
            logger.error(f"cleanup_empty_legacy_collections: list_collections failed: {e}", exc_info=True)
            return []
        for name in all_cols:
            # Only the bare `{prefix}{tenant_id}` matches; `_d{dim}` variants are skipped.
            if name not in prefixes:
                continue
            try:
                col = Collection(name, using=self.alias)
                try:
                    col.flush()
                except Exception:
                    pass
                count = col.num_entities
                if count == 0:
                    utility.drop_collection(name, using=self.alias)
                    dropped.append(name)
                    logger.info(f"[cleanup] dropped empty legacy collection: {name}")
                else:
                    logger.warning(
                        f"[cleanup] kept legacy collection {name}: has {count} entities — "
                        f"manual migration required before it can be dropped"
                    )
            except Exception as e:
                logger.error(f"[cleanup] failed on {name}: {e}", exc_info=True)
        return dropped

    def flush_tenant_collections(self, tenant_id: str) -> int:
        """
        强制 flush 本租户所有 collection 的 growing segment，让最近 upsert/delete
        立即对 search/query 可见，避开 Milvus 默认 autoflush 间隔（数十秒级）。

        使用场景：
        - 业务侧"标签更新后立即可见"这类需要强一致的同步操作
        - /api/v1/milvus/sync 收尾，让 ops 跑完立刻能在 Attu / search 验证

        不要在 hot path（每条 chunk insert 后）调用 —— flush 会立即 seal 当前
        growing segment，频繁 flush 会产出大量小 segment，影响检索性能。

        :return: 触发 flush 的 collection 数量（最佳努力，单个失败不影响其他）
        """
        if not self._ensure_connected():
            return 0
        flushed = 0
        for name in self._list_tenant_collections(tenant_id):
            try:
                Collection(name, using=self.alias).flush()
                flushed += 1
            except Exception as e:
                logger.warning(f"flush_tenant_collections: flush {name} failed: {e}")
        if flushed:
            logger.info(f"flush_tenant_collections: flushed {flushed} collection(s) for tenant={tenant_id}")
        return flushed

    def drop_collection(self, tenant_id: str) -> bool:
        """
        Drop ALL Milvus collections belonging to this tenant (all dims + legacy).
        :return: True if every matched collection was dropped (or none existed).
        """
        if not self._ensure_connected():
            return False

        collections = self._list_tenant_collections(tenant_id)
        if not collections:
            return True

        all_ok = True
        for name in collections:
            try:
                utility.drop_collection(name, using=self.alias)
                logger.info(f"Dropped Milvus collection {name}")
            except Exception as e:
                all_ok = False
                logger.error(f"Failed to drop Milvus collection {name}: {e}", exc_info=True)
        return all_ok

    def close(self) -> None:
        """Close Milvus connection"""
        if self.enabled and connections.has_connection(self.alias):
            connections.disconnect(self.alias)
            logger.info("Closed Milvus connection")
