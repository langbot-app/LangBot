from __future__ import annotations
import asyncio
from typing import Any, Dict
from langbot.pkg.vector.vdb import VectorDatabase, remember_bounded_set, runtime_cache_limit
from langbot.pkg.vector.filter_utils import normalize_filter, strip_unsupported_fields
from langbot.pkg.core import app
from langbot.pkg.utils import bounded_executor

try:
    from pymilvus import MilvusClient, DataType, CollectionSchema, FieldSchema
    from pymilvus.milvus_client.index import IndexParams

    MILVUS_AVAILABLE = True
except ImportError:
    MILVUS_AVAILABLE = False

# Milvus schema only stores these metadata fields; filter on other fields is
# silently dropped with a warning.
_MILVUS_SUPPORTED_FIELDS = {'text', 'file_id', 'chunk_uuid'}

# Callers use canonical metadata key 'uuid' but Milvus stores it as 'chunk_uuid'.
_MILVUS_FIELD_ALIASES = {'uuid': 'chunk_uuid'}


def _build_milvus_expr(filter_dict: dict[str, Any]) -> str:
    """Translate canonical filter dict into a Milvus boolean expression string."""
    triples = normalize_filter(filter_dict)
    triples = strip_unsupported_fields(triples, _MILVUS_SUPPORTED_FIELDS, _MILVUS_FIELD_ALIASES)
    if not triples:
        return ''

    parts: list[str] = []
    for field, op, value in triples:
        if op == '$eq':
            parts.append(f'{field} == {_milvus_literal(value)}')
        elif op == '$ne':
            parts.append(f'{field} != {_milvus_literal(value)}')
        elif op == '$gt':
            parts.append(f'{field} > {_milvus_literal(value)}')
        elif op == '$gte':
            parts.append(f'{field} >= {_milvus_literal(value)}')
        elif op == '$lt':
            parts.append(f'{field} < {_milvus_literal(value)}')
        elif op == '$lte':
            parts.append(f'{field} <= {_milvus_literal(value)}')
        elif op == '$in':
            items = ', '.join(_milvus_literal(v) for v in value)
            parts.append(f'{field} in [{items}]')
        elif op == '$nin':
            items = ', '.join(_milvus_literal(v) for v in value)
            parts.append(f'{field} not in [{items}]')
    return ' and '.join(parts)


def _milvus_literal(value: Any) -> str:
    """Format a Python value as a Milvus expression literal."""
    if isinstance(value, str):
        escaped = value.replace('\\', '\\\\').replace('"', '\\"')
        return f'"{escaped}"'
    return str(value)


class MilvusVectorDatabase(VectorDatabase):
    """Milvus vector database implementation"""

    def __init__(self, ap: app.Application, uri: str = 'milvus.db', token: str = None, db_name: str = None):
        """Initialize Milvus vector database

        Args:
            ap: Application instance
            uri: Milvus connection URI. For local file: "milvus.db"
                 For remote server: "http://localhost:19530"
            token: Optional authentication token for remote connections
        """
        if not MILVUS_AVAILABLE:
            raise ImportError(
                "Milvus support is not installed. Install LangBot with the 'milvus' extra: "
                "uv sync --extra milvus (source), uvx --from 'langbot[milvus]@latest' langbot (PyPI), "
                'or use the rockchin/langbot:<tag>-milvus Docker image.'
            )

        self.ap = ap
        self.uri = uri
        self.token = token
        self.db_name = db_name
        self.client = None
        self._collections: set[str] = set()
        self._runtime_cache_limit = runtime_cache_limit(ap)
        self._initialize_client()

    async def close(self) -> None:
        self._collections.clear()
        if self.client is not None:
            await bounded_executor.run_blocking_cleanup(self.client.close)
            self.client = None

    def _initialize_client(self):
        """Initialize Milvus client connection"""
        try:
            if self.token:
                self.client = MilvusClient(uri=self.uri, token=self.token, db_name=self.db_name)
            else:
                self.client = MilvusClient(uri=self.uri, db_name=self.db_name)
            self.ap.logger.info(f'Connected to Milvus at {self.uri}')
        except Exception as e:
            self.ap.logger.error(f'Failed to connect to Milvus: {e}')
            raise

    @staticmethod
    def _normalize_collection_name(collection: str) -> str:
        """Normalize collection name to comply with Milvus naming requirements.

        Milvus requirements:
        - First character must be an underscore or letter
        - Can only contain numbers, letters and underscores

        Args:
            collection: Original collection name (e.g., UUID with hyphens)

        Returns:
            Normalized collection name that complies with Milvus requirements
        """
        # Replace hyphens with underscores
        normalized = collection.replace('-', '_')

        # If first character is not a letter or underscore, prepend 'kb_'
        if normalized and not (normalized[0].isalpha() or normalized[0] == '_'):
            normalized = 'kb_' + normalized

        return normalized

    async def _ensure_vector_index(self, collection: str) -> None:
        """Ensure the vector field has an index.

        Args:
            collection: Normalized collection name
        """
        index_params = IndexParams()
        index_params.add_index(
            field_name='vector',
            index_type='AUTOINDEX',
            metric_type='COSINE',
        )
        await asyncio.to_thread(self.client.create_index, collection_name=collection, index_params=index_params)

    async def _get_or_create_collection_internal(self, collection: str, vector_size: int = None):
        """Internal method to get or create a Milvus collection with proper configuration.

        Args:
            collection: Collection name (corresponds to knowledge base UUID)
            vector_size: Dimension of the vectors (if None, defaults to 1536)
        """
        # Normalize collection name for Milvus compatibility
        collection = self._normalize_collection_name(collection)

        if collection in self._collections:
            return collection

        # Check if collection exists
        has_collection = await asyncio.to_thread(self.client.has_collection, collection_name=collection)

        if not has_collection:
            # Default dimension if not specified (for backward compatibility)
            if vector_size is None:
                vector_size = 1536

            fields = [
                FieldSchema(name='id', dtype=DataType.VARCHAR, is_primary=True, max_length=255),
                FieldSchema(name='vector', dtype=DataType.FLOAT_VECTOR, dim=vector_size),
                FieldSchema(name='text', dtype=DataType.VARCHAR, max_length=65535),
                FieldSchema(name='file_id', dtype=DataType.VARCHAR, max_length=255),
                FieldSchema(name='chunk_uuid', dtype=DataType.VARCHAR, max_length=255),
            ]

            schema = CollectionSchema(fields=fields, description='LangBot knowledge base vectors')

            await asyncio.to_thread(
                self.client.create_collection,
                collection_name=collection,
                schema=schema,
                metric_type='COSINE',
            )

            await self._ensure_vector_index(collection)
            self.ap.logger.info(
                f"Created Milvus collection '{collection}' with dimension={vector_size}, index=AUTOINDEX"
            )
        else:
            # Ensure index exists for existing collection
            await self._ensure_index_if_missing(collection)
            self.ap.logger.info(f"Milvus collection '{collection}' already exists")

        remember_bounded_set(self._collections, collection, self._runtime_cache_limit)
        return collection

    async def _ensure_index_if_missing(self, collection: str) -> None:
        """Check if index exists for collection and create if missing.

        Args:
            collection: Normalized collection name
        """
        try:
            indexes = await asyncio.to_thread(self.client.list_indexes, collection_name=collection)
            if 'vector' not in indexes:
                await self._ensure_vector_index(collection)
                self.ap.logger.info(f"Created index for existing Milvus collection '{collection}'")
        except Exception as e:
            self.ap.logger.warning(f"Could not verify/create index for collection '{collection}': {e}")

    async def collection_has_records(self, collection: str) -> bool | None:
        name = self._normalize_collection_name(collection)
        if not await asyncio.to_thread(self.client.has_collection, collection_name=name):
            return None
        rows = await asyncio.to_thread(self.client.query, collection_name=name, limit=1, output_fields=['chunk_uuid'])
        return bool(rows)

    async def get_or_create_collection(self, collection: str):
        """Get or create a Milvus collection (without vector size - will use default).

        Args:
            collection: Collection name (corresponds to knowledge base UUID)
        """
        collection = self._normalize_collection_name(collection)
        return await self._get_or_create_collection_internal(collection)

    async def add_embeddings(
        self,
        collection: str,
        ids: list[str],
        embeddings_list: list[list[float]],
        metadatas: list[dict[str, Any]],
        documents: list[str] | None = None,
    ) -> None:
        """Add vector embeddings to Milvus collection

        Args:
            collection: Collection name
            ids: List of unique IDs for each vector
            embeddings_list: List of embedding vectors
            metadatas: List of metadata dictionaries for each vector
        """
        collection = self._normalize_collection_name(collection)

        if not embeddings_list:
            return

        # Ensure collection exists with correct dimension
        vector_size = len(embeddings_list[0])
        await self._get_or_create_collection_internal(collection, vector_size)

        # Prepare data in Milvus format
        data = []
        for i, vector_id in enumerate(ids):
            metadata = metadatas[i] if metadatas and i < len(metadatas) else {}
            # Milvus requires all three columns even when Core owns the passage.
            entry = {
                'id': vector_id,
                'vector': embeddings_list[i],
                'text': metadata.get('text', ''),
                'file_id': metadata.get('file_id', ''),
                'chunk_uuid': metadata.get('uuid', ''),
            }
            data.append(entry)

        # Insert data into Milvus
        await asyncio.to_thread(self.client.insert, collection_name=collection, data=data)

        # Load collection for searching (Milvus requires this)
        await asyncio.to_thread(self.client.load_collection, collection_name=collection)

        self.ap.logger.info(f"Added {len(ids)} embeddings to Milvus collection '{collection}'")

    async def search(
        self,
        collection: str,
        query_embedding: list[float],
        k: int = 5,
        search_type: str = 'vector',
        query_text: str = '',
        filter: dict[str, Any] | None = None,
        vector_weight: float | None = None,
    ) -> Dict[str, Any]:
        """Search for similar vectors in Milvus collection

        Args:
            collection: Collection name
            query_embedding: Query vector
            k: Number of top results to return

        Returns:
            Dictionary with search results in Chroma-compatible format
        """
        collection = self._normalize_collection_name(collection)
        # Only writes create collections; a delayed query may follow a downgrade.
        if not await asyncio.to_thread(self.client.has_collection, collection_name=collection):
            return {'ids': [[]], 'metadatas': [[]], 'distances': [[]]}

        # Perform search
        search_params = {'metric_type': 'COSINE', 'params': {}}

        search_kwargs: dict[str, Any] = dict(
            collection_name=collection,
            data=[query_embedding],
            limit=k,
            search_params=search_params,
            output_fields=['text', 'file_id', 'chunk_uuid'],
        )
        if filter:
            expr = _build_milvus_expr(filter)
            if expr:
                search_kwargs['filter'] = expr

        results = await asyncio.to_thread(self.client.search, **search_kwargs)

        # Convert results to Chroma-compatible format
        # Milvus returns: [[ {id, distance, entity: {...}} ]]
        ids = []
        distances = []
        metadatas = []

        if results and len(results) > 0:
            for hit in results[0]:
                ids.append(hit.get('id', ''))
                distances.append(hit.get('distance', 0.0))

                # Build metadata from entity fields
                entity = hit.get('entity', {})
                metadata = {}
                if 'text' in entity:
                    metadata['text'] = entity['text']
                if 'file_id' in entity:
                    metadata['file_id'] = entity['file_id']
                if 'chunk_uuid' in entity:
                    metadata['uuid'] = entity['chunk_uuid']
                metadatas.append(metadata)

        # Return in Chroma-compatible format (nested lists)
        result = {'ids': [ids], 'distances': [distances], 'metadatas': [metadatas]}

        self.ap.logger.info(f"Milvus search in '{collection}' returned {len(ids)} results")
        return result

    async def delete_by_file_id(self, collection: str, file_id: str) -> None:
        """Delete vectors from collection by file_id

        Args:
            collection: Collection name
            file_id: File ID to filter deletion
        """
        collection = self._normalize_collection_name(collection)
        await self.get_or_create_collection(collection)

        # Delete entities matching the file_id
        await asyncio.to_thread(self.client.delete, collection_name=collection, filter=f'file_id == "{file_id}"')
        self.ap.logger.info(f"Deleted embeddings from Milvus collection '{collection}' with file_id: {file_id}")

    async def delete_by_filter(self, collection: str, filter: dict[str, Any]) -> int:
        collection = self._normalize_collection_name(collection)
        await self.get_or_create_collection(collection)

        expr = _build_milvus_expr(filter)
        if not expr:
            self.ap.logger.warning(
                f"Milvus delete_by_filter on '{collection}': filter produced empty expression, skipping"
            )
            return 0

        await asyncio.to_thread(self.client.delete, collection_name=collection, filter=expr)
        self.ap.logger.info(f"Deleted embeddings from Milvus collection '{collection}' by filter")
        return 0  # Milvus delete does not return a count

    async def list_by_filter(
        self,
        collection: str,
        filter: dict[str, Any] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        collection = self._normalize_collection_name(collection)
        await self.get_or_create_collection(collection)

        query_kwargs: dict[str, Any] = dict(
            collection_name=collection,
            output_fields=['text', 'file_id', 'chunk_uuid'],
            limit=limit,
            offset=offset,
        )
        if filter:
            expr = _build_milvus_expr(filter)
            if expr:
                query_kwargs['filter'] = expr

        results = await asyncio.to_thread(self.client.query, **query_kwargs)

        items = []
        for row in results:
            items.append(
                {
                    'id': row.get('id', ''),
                    'document': row.get('text'),
                    'metadata': {
                        'text': row.get('text', ''),
                        'file_id': row.get('file_id', ''),
                        'uuid': row.get('chunk_uuid', ''),
                    },
                }
            )

        # Milvus query with count(*)
        total = -1
        try:
            count_kwargs: dict[str, Any] = dict(
                collection_name=collection,
                output_fields=['count(*)'],
            )
            if filter:
                expr = _build_milvus_expr(filter)
                if expr:
                    count_kwargs['filter'] = expr
            count_result = await asyncio.to_thread(self.client.query, **count_kwargs)
            if count_result:
                total = count_result[0].get('count(*)', -1)
        except Exception:
            pass

        return items, total

    async def delete_collection(self, collection: str):
        """Delete a Milvus collection

        Args:
            collection: Collection name to delete
        """
        collection = self._normalize_collection_name(collection)

        self._collections.discard(collection)

        # Check if collection exists before attempting deletion
        has_collection = await asyncio.to_thread(self.client.has_collection, collection_name=collection)

        if has_collection:
            await asyncio.to_thread(self.client.drop_collection, collection_name=collection)
            self.ap.logger.info(f"Deleted Milvus collection '{collection}'")
        else:
            self.ap.logger.warning(f"Milvus collection '{collection}' not found")
