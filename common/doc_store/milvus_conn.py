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
    def __init__(self):
        # Load Milvus configuration, environment variables take precedence over config file
        milvus_config = get_base_config("milvus", {})
        self.host = os.getenv("MILVUS_HOST", milvus_config.get("host", "localhost"))
        self.port = os.getenv("MILVUS_PORT", milvus_config.get("port", "19530"))
        self.enabled = os.getenv("MILVUS_ENABLED", str(milvus_config.get("enabled", False))).lower() == "true"
        self.alias = "default"

        if self.enabled:
            logger.info(f"Milvus is enabled (MILVUS_ENABLED={self.enabled}), connecting to {self.host}:{self.port}")
            # Import pymilvus dynamically
            try:
                global connections, Collection, FieldSchema, DataType, CollectionSchema, utility
                from pymilvus import connections, Collection, FieldSchema, DataType, CollectionSchema, utility
                logger.info("Successfully imported pymilvus")
                self.connect()
            except ImportError as e:
                logger.error(f"Failed to import pymilvus: {e}, Milvus feature will be disabled")
                logger.error("To enable Milvus support, please install it with: pip install pymilvus>=2.4.0")
                self.enabled = False
            except Exception as e:
                logger.error(f"Unexpected error during Milvus initialization: {e}", exc_info=True)
                self.enabled = False
        else:
            logger.info("Milvus is disabled (MILVUS_ENABLED=false), skipping connection")

    def connect(self) -> None:
        """Connect to Milvus server"""
        if not self.enabled:
            return

        try:
            if connections.has_connection(self.alias):
                connections.disconnect(self.alias)

            connections.connect(
                alias=self.alias,
                host=self.host,
                port=self.port
            )
            logger.info("Successfully connected to Milvus")
        except Exception as e:
            logger.error(f"Failed to connect to Milvus: {e}", exc_info=True)
            # Disable on connection failure
            self.enabled = False

    def _get_collection_name(self, tenant_id: str) -> str:
        """Get Milvus collection name for a tenant, follows same pattern as ES index"""
        return f"ragflow_{tenant_id}"

    @staticmethod
    def _escape_string(value: str) -> str:
        """Escape special characters in string for Milvus expression"""
        return value.replace('"', '\\"')

    def ensure_collection(self, tenant_id: str, vector_dim: int) -> Optional[Collection]:
        """
        Ensure collection exists for a tenant, create if not present
        :param tenant_id: Tenant ID
        :param vector_dim: Dimension of the embedding vectors
        :return: Collection object if successful, None otherwise
        """
        if not self.enabled:
            return None

        collection_name = self._get_collection_name(tenant_id)

        try:
            if utility.has_collection(collection_name, using=self.alias):
                collection = Collection(collection_name, using=self.alias)
                # Check if vector dimension matches
                for field in collection.schema.fields:
                    if field.name == "vector" and field.params["dim"] != vector_dim:
                        logger.error(f"Collection {collection_name} exists but has vector dimension {field.params['dim']}, expected {vector_dim}")
                        return None
                return collection

            # Create collection schema
            fields = [
                FieldSchema(name="chunk_id", dtype=DataType.VARCHAR, max_length=64, is_primary=True),
                FieldSchema(name="kb_id", dtype=DataType.VARCHAR, max_length=64),
                FieldSchema(name="doc_id", dtype=DataType.VARCHAR, max_length=64),
                FieldSchema(name="tag_kwd", dtype=DataType.ARRAY, element_type=DataType.VARCHAR, max_capacity=50, max_length=128),
                FieldSchema(name="vector", dtype=DataType.FLOAT_VECTOR, dim=vector_dim)
            ]

            schema = CollectionSchema(fields, description=f"Collection for tenant {tenant_id}")
            collection = Collection(name=collection_name, schema=schema, using=self.alias)

            # Create indexes
            # Vector index using HNSW with cosine similarity
            vector_index_params = {
                "metric_type": "COSINE",
                "index_type": "HNSW",
                "params": {"M": 16, "efConstruction": 256}
            }
            collection.create_index("vector", vector_index_params)

            # Scalar index for kb_id
            collection.create_index("kb_id", {"index_type": "Trie"})

            logger.info(f"Created collection {collection_name} with vector dimension {vector_dim}")
            return collection

        except Exception as e:
            logger.error(f"Failed to ensure collection {collection_name}: {e}", exc_info=True)
            return None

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
        if not self.enabled or not chunks:
            return False

        # Validate input parameters
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return False

        if not isinstance(chunks, list):
            logger.error("chunks parameter must be a list")
            return False

        try:
            # Extract vector dimension from first chunk
            first_chunk = chunks[0]
            vector_field = None
            for key in first_chunk.keys():
                if key.startswith("q_") and key.endswith("_vec"):
                    vector_field = key
                    break

            if not vector_field:
                logger.error("No vector field found in chunks")
                return False

            vector_dim = len(first_chunk[vector_field])

            # Ensure collection exists
            collection = self.ensure_collection(tenant_id, vector_dim)
            if not collection:
                return False

            # Prepare data for insertion
            chunk_ids = []
            kb_ids = []
            doc_ids = []
            tag_kwds = []
            vectors = []

            for chunk in chunks:
                chunk_ids.append(chunk["id"])
                # Handle kb_id which may be a list
                kb_id = chunk.get("kb_id", "")
                if isinstance(kb_id, list) and kb_id:
                    kb_id = kb_id[0]
                kb_ids.append(str(kb_id))
                doc_ids.append(chunk.get("doc_id", ""))
                tag_kwds.append(chunk.get("tag_kwd", []))
                vectors.append(chunk[vector_field])

            # Insert into Milvus
            data = [chunk_ids, kb_ids, doc_ids, tag_kwds, vectors]
            collection.insert(data)

            logger.debug(f"Successfully inserted {len(chunks)} chunks into Milvus collection {self._get_collection_name(tenant_id)}")
            return True

        except Exception as e:
            logger.error(f"Failed to insert chunks into Milvus: {e}", exc_info=True)
            return False

    def delete_by_doc_id(self, tenant_id: str, doc_id: str) -> int:
        """
        Delete all chunks belonging to a document
        :param tenant_id: Tenant ID
        :param doc_id: Document ID
        :return: Number of deleted chunks, 0 if failed
        """
        if not self.enabled:
            return 0

        # Validate input parameters
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return 0

        if not isinstance(doc_id, str) or len(doc_id.strip()) == 0:
            logger.error("Invalid doc_id parameter")
            return 0

        collection_name = self._get_collection_name(tenant_id)

        try:
            if not utility.has_collection(collection_name, using=self.alias):
                logger.debug(f"Collection {collection_name} does not exist, no chunks to delete")
                return 0

            collection = Collection(collection_name, using=self.alias)
            escaped_doc_id = self._escape_string(doc_id)
            expr = f'doc_id == "{escaped_doc_id}"'
            res = collection.delete(expr)

            deleted_count = res.delete_count if hasattr(res, 'delete_count') else 0
            logger.debug(f"Deleted {deleted_count} chunks from document {doc_id} in Milvus")
            return deleted_count

        except Exception as e:
            logger.error(f"Failed to delete document {doc_id} from Milvus: {e}", exc_info=True)
            return 0

    def delete_by_chunk_ids(self, tenant_id: str, chunk_ids: List[str]) -> int:
        """
        Delete specific chunks by their IDs
        :param tenant_id: Tenant ID
        :param chunk_ids: List of chunk IDs to delete
        :return: Number of deleted chunks, 0 if failed
        """
        if not self.enabled or not chunk_ids:
            return 0

        # Validate input parameters
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return 0

        if not isinstance(chunk_ids, list) or len(chunk_ids) == 0:
            logger.error("Invalid chunk_ids parameter")
            return 0

        collection_name = self._get_collection_name(tenant_id)

        try:
            if not utility.has_collection(collection_name, using=self.alias):
                logger.debug(f"Collection {collection_name} does not exist, no chunks to delete")
                return 0

            collection = Collection(collection_name, using=self.alias)

            # Format chunk IDs for Milvus query
            formatted_ids = ', '.join([f'"{self._escape_string(cid)}"' for cid in chunk_ids])
            expr = f'chunk_id in [{formatted_ids}]'

            res = collection.delete(expr)

            deleted_count = res.delete_count if hasattr(res, 'delete_count') else 0
            logger.debug(f"Deleted {deleted_count} chunks from Milvus")
            return deleted_count

        except Exception as e:
            logger.error(f"Failed to delete chunks from Milvus: {e}", exc_info=True)
            return 0

    def delete_by_kb_id(self, tenant_id: str, kb_id: str) -> int:
        """
        Delete all chunks belonging to a knowledge base
        :param tenant_id: Tenant ID
        :param kb_id: Knowledge base ID
        :return: Number of deleted chunks, 0 if failed
        """
        if not self.enabled:
            return 0

        # Validate input parameters
        if not isinstance(tenant_id, str) or len(tenant_id.strip()) == 0:
            logger.error("Invalid tenant_id parameter")
            return 0

        if not isinstance(kb_id, str) or len(kb_id.strip()) == 0:
            logger.error("Invalid kb_id parameter")
            return 0

        collection_name = self._get_collection_name(tenant_id)

        try:
            if not utility.has_collection(collection_name, using=self.alias):
                logger.debug(f"Collection {collection_name} does not exist, no chunks to delete")
                return 0

            collection = Collection(collection_name, using=self.alias)
            escaped_kb_id = self._escape_string(kb_id)
            expr = f'kb_id == "{escaped_kb_id}"'
            res = collection.delete(expr)

            deleted_count = res.delete_count if hasattr(res, 'delete_count') else 0
            logger.debug(f"Deleted {deleted_count} chunks from knowledge base {kb_id} in Milvus")
            return deleted_count

        except Exception as e:
            logger.error(f"Failed to delete knowledge base {kb_id} from Milvus: {e}", exc_info=True)
            return 0

    def drop_collection(self, tenant_id: str) -> bool:
        """
        Drop an entire tenant collection
        :param tenant_id: Tenant ID
        :return: True if successful, False otherwise
        """
        if not self.enabled:
            return False

        collection_name = self._get_collection_name(tenant_id)

        try:
            if utility.has_collection(collection_name, using=self.alias):
                utility.drop_collection(collection_name, using=self.alias)
                logger.info(f"Dropped Milvus collection {collection_name}")
            return True

        except Exception as e:
            logger.error(f"Failed to drop Milvus collection {collection_name}: {e}", exc_info=True)
            return False

    def close(self) -> None:
        """Close Milvus connection"""
        if self.enabled and connections.has_connection(self.alias):
            connections.disconnect(self.alias)
            logger.info("Closed Milvus connection")
