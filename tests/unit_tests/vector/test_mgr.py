"""Tests for VectorDBManager provider selection logic.

Tests the initialization logic that selects the appropriate VDB backend
based on configuration, without actually creating real VDB instances.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.utils.import_isolation import isolated_sys_modules


class TestVectorDBManagerInitialization:
    """Tests for VectorDBManager.initialize provider selection."""

    def _create_mock_app(self, vdb_config: dict | None):
        """Create mock app with vdb configuration."""
        mock_app = MagicMock()
        mock_app.instance_config = MagicMock()
        mock_app.instance_config.data = MagicMock()
        mock_app.instance_config.data.get = MagicMock(return_value=vdb_config)
        mock_app.logger = MagicMock()
        mock_app.logger.info = MagicMock()
        mock_app.logger.warning = MagicMock()
        return mock_app

    def _make_vector_import_mocks(self):
        """Create mocks for VDB backends to prevent real imports."""
        mocks = {}

        # Mock core.app to break circular import
        mocks['langbot.pkg.core.app'] = MagicMock()

        # Mock all VDB backend implementations
        for backend in ['chroma', 'qdrant', 'seekdb', 'milvus', 'pgvector_db', 'valkey_search']:
            mocks[f'langbot.pkg.vector.vdbs.{backend}'] = MagicMock()

        return mocks

    @pytest.mark.asyncio
    async def test_explicit_none_does_not_fall_back_to_chroma(self):
        from langbot.pkg.vector.mgr import VectorDBManager

        mgr = VectorDBManager(self._create_mock_app({'use': 'none'}))
        await mgr.initialize()
        assert not mgr.enabled
        assert mgr.get_supported_search_types() == []
        with pytest.raises(RuntimeError, match='disabled'):
            await mgr._ensure_backend()
        assert mgr.vector_db is None

    @pytest.mark.asyncio
    async def test_initialize_no_config_defaults_to_chroma(self):
        """No vdb config defaults to Chroma."""
        mock_app = self._create_mock_app(None)

        mocks = self._make_vector_import_mocks()
        # Create mock Chroma class
        mock_chroma_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase = mock_chroma_class

        with isolated_sys_modules(mocks):
            # Import after mocking
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            # Chroma should be instantiated
            mock_chroma_class.assert_called_once_with(mock_app)
            mock_app.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_initialize_chroma_backend(self):
        """Explicit chroma config uses Chroma backend."""
        vdb_config = {'use': 'chroma'}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_chroma_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase = mock_chroma_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_chroma_class.assert_called_once_with(mock_app)
            mock_app.logger.info.assert_called()

    @pytest.mark.asyncio
    async def test_initialize_qdrant_backend(self):
        """Qdrant config uses Qdrant backend."""
        vdb_config = {'use': 'qdrant'}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_qdrant_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.qdrant'].QdrantVectorDatabase = mock_qdrant_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_qdrant_class.assert_called_once_with(mock_app)

    @pytest.mark.asyncio
    async def test_initialize_seekdb_backend(self):
        """SeekDB config uses SeekDB backend."""
        vdb_config = {'use': 'seekdb'}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_seekdb_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.seekdb'].SeekDBVectorDatabase = mock_seekdb_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_seekdb_class.assert_called_once_with(mock_app)

    @pytest.mark.asyncio
    async def test_initialize_valkey_search_backend(self):
        """Valkey Search config uses ValkeySearchVectorDatabase backend."""
        vdb_config = {'use': 'valkey_search'}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_valkey_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.valkey_search'].ValkeySearchVectorDatabase = mock_valkey_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_valkey_class.assert_called_once_with(mock_app)

    @pytest.mark.asyncio
    async def test_initialize_milvus_backend_with_uri(self):
        """Milvus config with custom URI."""
        vdb_config = {
            'use': 'milvus',
            'milvus': {'uri': 'http://localhost:19530', 'token': 'root:Milvus', 'db_name': 'langbot_db'},
        }
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_milvus_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.milvus'].MilvusVectorDatabase = mock_milvus_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_milvus_class.assert_called_once_with(
                mock_app, uri='http://localhost:19530', token='root:Milvus', db_name='langbot_db'
            )

    @pytest.mark.asyncio
    async def test_initialize_milvus_backend_defaults(self):
        """Milvus defaults when config not fully specified."""
        vdb_config = {'use': 'milvus'}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_milvus_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.milvus'].MilvusVectorDatabase = mock_milvus_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            # Should use default values
            mock_milvus_class.assert_called_once_with(mock_app, uri='./data/milvus.db', token=None, db_name='default')

    @pytest.mark.asyncio
    async def test_initialize_pgvector_with_connection_string(self):
        """pgvector with connection string."""
        vdb_config = {'use': 'pgvector', 'pgvector': {'connection_string': 'postgresql://user:pass@host:5432/langbot'}}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_pgvector_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.pgvector_db'].PgVectorDatabase = mock_pgvector_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_pgvector_class.assert_called_once_with(
                mock_app,
                connection_string='postgresql://user:pass@host:5432/langbot',
                use_business_database=False,
                allowed_dimensions=[384, 512, 768, 1024, 1536, 2048, 3072],
            )

    @pytest.mark.asyncio
    async def test_initialize_pgvector_with_individual_params(self):
        """pgvector with individual connection parameters."""
        vdb_config = {
            'use': 'pgvector',
            'pgvector': {
                'host': 'db.example.com',
                'port': 5433,
                'database': 'vectordb',
                'user': 'admin',
                'password': 'secret',
            },
        }
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_pgvector_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.pgvector_db'].PgVectorDatabase = mock_pgvector_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_pgvector_class.assert_called_once_with(
                mock_app,
                host='db.example.com',
                port=5433,
                database='vectordb',
                user='admin',
                password='secret',
                use_business_database=False,
                allowed_dimensions=[384, 512, 768, 1024, 1536, 2048, 3072],
            )

    @pytest.mark.asyncio
    async def test_initialize_pgvector_defaults(self):
        """pgvector defaults when no config params."""
        vdb_config = {'use': 'pgvector'}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_pgvector_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.pgvector_db'].PgVectorDatabase = mock_pgvector_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_pgvector_class.assert_called_once_with(
                mock_app,
                host='localhost',
                port=5432,
                database='langbot',
                user='postgres',
                password='postgres',
                use_business_database=False,
                allowed_dimensions=[384, 512, 768, 1024, 1536, 2048, 3072],
            )

    @pytest.mark.asyncio
    async def test_initialize_pgvector_with_shared_business_database(self):
        vdb_config = {
            'use': 'pgvector',
            'pgvector': {
                'use_business_database': True,
                'allowed_dimensions': [768, 1536],
            },
        }
        mock_app = self._create_mock_app(vdb_config)
        mocks = self._make_vector_import_mocks()
        mock_pgvector_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.pgvector_db'].PgVectorDatabase = mock_pgvector_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_pgvector_class.assert_called_once_with(
                mock_app,
                use_business_database=True,
                allowed_dimensions=[768, 1536],
            )

    @pytest.mark.asyncio
    async def test_initialize_unknown_backend_defaults_to_chroma(self):
        """Unknown vdb type defaults to Chroma with warning."""
        vdb_config = {'use': 'unknown_backend'}
        mock_app = self._create_mock_app(vdb_config)

        mocks = self._make_vector_import_mocks()
        mock_chroma_class = MagicMock()
        mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase = mock_chroma_class

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)

            await mgr.initialize()

            mock_chroma_class.assert_called_once_with(mock_app)
            mock_app.logger.warning.assert_called()
            # Should warn about no valid backend
            warning_msg = mock_app.logger.warning.call_args[0][0]
            assert 'No valid' in warning_msg or 'defaulting' in warning_msg


class TestVectorDBManagerProxies:
    """Tests for VectorDBManager proxy methods."""

    def test_get_supported_search_types_initializes_selected_backend(self):
        """Capability discovery uses the selected backend even before its first query."""
        mock_app = MagicMock()
        mock_app.instance_config = MagicMock()
        mock_app.instance_config.data = MagicMock()
        mock_app.instance_config.data.get = MagicMock(return_value=None)
        mock_app.logger = MagicMock()

        mocks = {'langbot.pkg.core.app': MagicMock()}
        for backend in ['chroma', 'qdrant', 'seekdb', 'milvus', 'pgvector_db']:
            mocks[f'langbot.pkg.vector.vdbs.{backend}'] = MagicMock()

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager
            from langbot.pkg.vector.vdb import SearchType

            backend_class = mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase
            backend_class.return_value.supported_search_types.return_value = [
                SearchType.VECTOR,
                SearchType.FULL_TEXT,
                SearchType.HYBRID,
            ]

            mgr = VectorDBManager(mock_app)
            mgr.vector_db = None  # Explicitly None

            result = mgr.get_supported_search_types()
            assert result == ['vector', 'full_text', 'hybrid']
            backend_class.assert_called_once_with(mock_app)

    def test_get_supported_search_types_with_vector_db(self):
        """get_supported_search_types delegates to vector_db."""
        mock_app = MagicMock()

        # Create mock vector_db with supported_search_types
        mock_vector_db = MagicMock()
        mock_vector_db.supported_search_types = MagicMock(
            return_value=[
                MagicMock(value='vector'),
                MagicMock(value='full_text'),
            ]
        )

        mocks = {'langbot.pkg.core.app': MagicMock()}
        for backend in ['chroma', 'qdrant', 'seekdb', 'milvus', 'pgvector_db']:
            mocks[f'langbot.pkg.vector.vdbs.{backend}'] = MagicMock()

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)
            mgr.vector_db = mock_vector_db

            result = mgr.get_supported_search_types()
            assert result == ['vector', 'full_text']

    @pytest.mark.asyncio
    async def test_shutdown_closes_backend_and_releases_reference(self):
        mock_app = MagicMock()
        mocks = {'langbot.pkg.core.app': MagicMock()}

        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            mgr = VectorDBManager(mock_app)
            backend = MagicMock()
            backend.close = AsyncMock()
            mgr.vector_db = backend

            await mgr.shutdown()

            backend.close.assert_awaited_once_with()
            assert mgr.vector_db is None


class TestLazyVectorBackend:
    _create_mock_app = TestVectorDBManagerInitialization._create_mock_app
    _make_vector_import_mocks = TestVectorDBManagerInitialization._make_vector_import_mocks

    @pytest.mark.asyncio
    async def test_concurrent_first_access_shares_backend(self):
        import asyncio

        app = self._create_mock_app({'use': 'chroma'})
        mocks = self._make_vector_import_mocks()
        factory = mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase
        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            manager = VectorDBManager(app)
            assert manager.vector_db is None
            factory.assert_not_called()
            await asyncio.gather(*(manager.initialize() for _ in range(16)))
            factory.assert_called_once_with(app)
            assert manager.vector_db is factory.return_value

    @pytest.mark.asyncio
    async def test_backend_is_created_off_the_event_loop(self):
        import threading

        app = self._create_mock_app({'use': 'chroma'})
        mocks = self._make_vector_import_mocks()
        factory = mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase
        creator_threads = []
        factory.side_effect = lambda *_args: creator_threads.append(threading.get_ident()) or MagicMock()
        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            manager = VectorDBManager(app)
            await manager.initialize()
        assert creator_threads and creator_threads[0] != threading.get_ident()

    @pytest.mark.asyncio
    async def test_failed_creation_can_retry(self):
        app = self._create_mock_app({'use': 'chroma'})
        mocks = self._make_vector_import_mocks()
        factory = mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase
        backend = MagicMock()
        factory.side_effect = [RuntimeError('unavailable'), backend]
        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            manager = VectorDBManager(app)
            with pytest.raises(RuntimeError, match='unavailable'):
                await manager.initialize()
            assert manager.vector_db is None
            await manager.initialize()
            assert manager.vector_db is backend
            assert factory.call_count == 2

    @pytest.mark.asyncio
    async def test_unused_shutdown_does_not_create_or_reopen_backend(self):
        app = self._create_mock_app({'use': 'chroma'})
        mocks = self._make_vector_import_mocks()
        factory = mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase
        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            manager = VectorDBManager(app)
            await manager.shutdown()
            await manager.shutdown()
            with pytest.raises(RuntimeError, match='closed'):
                await manager.initialize()
            factory.assert_not_called()

    @pytest.mark.asyncio
    async def test_other_backend_does_not_import_pgvector(self):
        import sys

        with isolated_sys_modules({'langbot.pkg.core.app': MagicMock()}):
            from langbot.pkg.vector.mgr import VectorDBManager

            manager = VectorDBManager(self._create_mock_app({'use': 'chroma'}))
            manager.vector_db = object()
            module_name = 'langbot.pkg.vector.vdbs.pgvector_db'
            original = sys.modules.pop(module_name, None)
            try:
                assert await manager._pgvector_database() is None
                assert module_name not in sys.modules
            finally:
                if original is not None:
                    sys.modules[module_name] = original

    @pytest.mark.asyncio
    async def test_invalid_context_does_not_initialize_backend(self):
        from langbot.pkg.api.http.authz import WorkspaceRequiredError

        app = self._create_mock_app({'use': 'chroma'})
        mocks = self._make_vector_import_mocks()
        factory = mocks['langbot.pkg.vector.vdbs.chroma'].ChromaVectorDatabase
        with isolated_sys_modules(mocks):
            from langbot.pkg.vector.mgr import VectorDBManager

            manager = VectorDBManager(app)
            with pytest.raises(WorkspaceRequiredError):
                await manager.search(None, 'kb', [1.0], 5)
            factory.assert_not_called()
