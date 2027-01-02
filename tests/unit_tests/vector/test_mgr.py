"""Driver selection, effective settings and lifetime at the vector backend boundary."""

import asyncio
import inspect
import logging
import sys
import threading
from types import SimpleNamespace

import pytest

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.vector.mgr import VectorDBManager
from langbot.pkg.vector.vdbs import chroma, milvus, pgvector_db, qdrant, seekdb, valkey_search


pytestmark = pytest.mark.asyncio


def manager(config):
    data = {} if config is None else {'vdb': config}
    app = SimpleNamespace(instance_config=SimpleNamespace(data=data), logger=logging.getLogger(__name__))
    return VectorDBManager(app)


@pytest.fixture
def stores(monkeypatch):
    """No external clients. Use the drivers' real defaults and advertised search modes."""
    opened = []

    class Store:
        def __init__(self, driver, app, options):
            self.driver = driver
            self.app = app
            self.options = options
            self.thread = threading.get_ident()
            self.closes = 0

        def supported_search_types(self):
            return self.driver.supported_search_types()

        async def close(self):
            self.closes += 1

    def install(module, driver):
        signature = inspect.signature(driver)

        def create(*args, **kwargs):
            settings = signature.bind(*args, **kwargs)
            settings.apply_defaults()
            options = settings.arguments
            db = Store(driver, options.pop('ap'), options)
            opened.append(db)
            return db

        monkeypatch.setattr(module, driver.__name__, create)

    install(chroma, chroma.ChromaVectorDatabase)
    install(qdrant, qdrant.QdrantVectorDatabase)
    install(seekdb, seekdb.SeekDBVectorDatabase)
    install(valkey_search, valkey_search.ValkeySearchVectorDatabase)
    install(milvus, milvus.MilvusVectorDatabase)
    install(pgvector_db, pgvector_db.PgVectorDatabase)
    return opened


@pytest.mark.parametrize(
    'config,driver',
    [
        (None, chroma.ChromaVectorDatabase),
        ({'use': 'unknown'}, chroma.ChromaVectorDatabase),
        ({'use': 'chroma'}, chroma.ChromaVectorDatabase),
        ({'use': 'qdrant'}, qdrant.QdrantVectorDatabase),
        ({'use': 'seekdb'}, seekdb.SeekDBVectorDatabase),
        ({'use': 'valkey_search'}, valkey_search.ValkeySearchVectorDatabase),
    ],
)
async def test_selected_driver_publishes_its_search_modes(stores, caplog, config, driver):
    db = manager(config)
    modes = [mode.value for mode in driver.supported_search_types()]
    assert db.get_supported_search_types() == modes
    await db.initialize()
    (store,) = stores
    assert store.driver is driver and store.app is db.ap
    assert db.get_supported_search_types() == modes
    if config is None or config['use'] == 'unknown':
        assert any(r.levelno == logging.WARNING and 'Chroma' in r.message for r in caplog.records)
    await db.shutdown()
    assert store.closes == 1


@pytest.mark.parametrize(
    'settings,expected',
    [
        ({}, {'uri': './data/milvus.db', 'token': None, 'db_name': 'default'}),
        (
            {'uri': 'https://milvus.invalid', 'token': 'fixture', 'db_name': 'workspace'},
            {'uri': 'https://milvus.invalid', 'token': 'fixture', 'db_name': 'workspace'},
        ),
    ],
)
async def test_milvus_connection_options(stores, settings, expected):
    db = manager({'use': 'milvus', 'milvus': settings})
    await db.initialize()
    (store,) = stores
    assert store.options == expected
    await db.shutdown()


@pytest.mark.parametrize(
    'settings',
    [
        {},
        {'host': 'db.invalid', 'port': 5433, 'database': 'vectors', 'user': 'test', 'password': 'fixture'},
        {'connection_string': 'postgresql://db.invalid/vectors', 'host': 'ignored.invalid'},
        {'use_business_database': True, 'allowed_dimensions': [768, 1536], 'connection_string': 'ignored'},
    ],
    ids=['defaults', 'individual', 'url', 'shared'],
)
async def test_pgvector_connection_precedence_and_index_dimensions(stores, settings):
    db = manager({'use': 'pgvector', 'pgvector': settings})
    await db.initialize()
    (store,) = stores
    options = store.options
    assert options['use_business_database'] is settings.get('use_business_database', False)
    assert list(options['allowed_dimensions']) == settings.get(
        'allowed_dimensions', [384, 512, 768, 1024, 1536, 2048, 3072]
    )
    if options['use_business_database']:
        assert options['connection_string'] is None
    elif 'connection_string' in settings:
        assert options['connection_string'] == 'postgresql://db.invalid/vectors'
    else:
        defaults = {
            'host': 'localhost',
            'port': 5432,
            'database': 'langbot',
            'user': 'postgres',
            'password': 'postgres',
        }
        assert options['connection_string'] is None
        assert {k: options[k] for k in defaults} == (settings or defaults)
    await db.shutdown()


async def test_disabled_store_and_invalid_search_never_open_a_client(stores):
    disabled = manager({'use': 'none'})
    await disabled.initialize()
    assert not disabled.enabled
    assert disabled.get_supported_search_types() == []
    with pytest.raises(RuntimeError, match='disabled'):
        await disabled.supports_chunk_reuse()

    db = manager({'use': 'chroma'})
    with pytest.raises(WorkspaceRequiredError):
        await db.search(None, 'kb', [1.0], 5)
    await db.shutdown()
    with pytest.raises(RuntimeError, match='closed'):
        await db.initialize()
    assert not stores


async def test_concurrent_first_use_after_failure_shares_and_releases_one_store(stores, monkeypatch):
    db = manager({'use': 'chroma'})
    assert not stores

    def unavailable(ap):
        raise RuntimeError('unavailable')

    with monkeypatch.context() as failure:
        failure.setattr(chroma, 'ChromaVectorDatabase', unavailable)
        with pytest.raises(RuntimeError, match='unavailable'):
            await db.initialize()

    await asyncio.gather(*(db.initialize() for _ in range(16)))
    (store,) = stores
    assert store.thread != threading.get_ident()
    assert db.get_supported_search_types() == ['vector', 'full_text', 'hybrid']
    await db.shutdown()
    await db.shutdown()
    assert db.vector_db is None and store.closes == 1
    assert stores == [store]


async def test_non_postgres_lookup_does_not_import_pgvector(stores, monkeypatch):
    # The optional backend must stay unloaded during routing for other stores.
    module = pgvector_db.__name__
    monkeypatch.delitem(sys.modules, module)
    db = manager({'use': 'chroma'})
    assert await db._pgvector_database() is None
    assert module not in sys.modules
    await db.shutdown()
