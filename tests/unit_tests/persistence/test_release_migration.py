from __future__ import annotations

import asyncio
import copy
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy
import yaml

from langbot.__main__ import _build_parser
from langbot.pkg.cloud.bootstrap import SUPPORTED_PGVECTOR_DIMENSIONS
from langbot.pkg.core import app as core_app
from langbot.pkg.core import release_migration as core_release_migration
from langbot.pkg.persistence import release_migration
from langbot.pkg.persistence.mgr import (
    _RELEASE_MIGRATION_ADVISORY_LOCK_ID,
    PersistenceManager,
    PersistenceMode,
)
from langbot.pkg.utils import constants


def _cloud_config(*, database_use: str = 'postgresql', runtime_user: str = 'langbot_runtime') -> dict:
    return {
        'database': {
            'use': database_use,
            'postgresql': {
                'host': 'runtime-db',
                'port': 5432,
                'user': runtime_user,
                'password': 'runtime-secret',
                'database': 'langbot',
            },
            'cloud_migration': {
                'operator_dsn_env': 'TEST_LANGBOT_OPERATOR_DSN',
            },
        },
        'vdb': {
            'use': 'pgvector',
            'pgvector': {
                'use_business_database': True,
                'allowed_dimensions': [384, 1536],
            },
        },
    }


def _operator_environ(
    *,
    user: str = 'langbot_migrator',
    database: str = 'langbot',
    host: str = 'runtime-db',
    port: int = 5432,
) -> dict[str, str]:
    return {
        'TEST_LANGBOT_OPERATOR_DSN': (f'postgresql://{user}:operator%40secret@{host}:{port}/{database}?sslmode=require')
    }


def test_cloud_migration_cli_is_explicit() -> None:
    args = _build_parser().parse_args(['migrate', '--cloud'])
    assert args.command == 'migrate'
    assert args.cloud is True

    with pytest.raises(SystemExit) as exc_info:
        _build_parser().parse_args(['migrate'])
    assert exc_info.value.code == 2


def test_operator_url_is_separate_and_preserves_escaped_secret() -> None:
    url = release_migration._operator_database_url(
        _cloud_config(),
        environ=_operator_environ(),
    )

    assert url.drivername == 'postgresql+asyncpg'
    assert url.username == 'langbot_migrator'
    assert url.password == 'operator@secret'
    assert url.host == 'runtime-db'
    assert url.port == 5432
    assert url.database == 'langbot'
    assert url.query['ssl'] == 'require'
    assert 'sslmode' not in url.query


@pytest.mark.parametrize(
    ('config', 'environ', 'message'),
    [
        (_cloud_config(database_use='sqlite'), _operator_environ(), 'SQLite fallback is forbidden'),
        (_cloud_config(), {}, 'requires the operator DSN'),
        (_cloud_config(), {'TEST_LANGBOT_OPERATOR_DSN': 'not a secret://operator-password'}, 'DSN is invalid'),
        (
            _cloud_config(),
            {'TEST_LANGBOT_OPERATOR_DSN': 'postgresql://operator:secret@runtime-db:not-a-port/langbot'},
            'DSN is invalid',
        ),
        (_cloud_config(), _operator_environ(user='langbot_runtime'), 'distinct operator role'),
        (_cloud_config(), _operator_environ(database='another_database'), 'configured runtime database'),
        (_cloud_config(), _operator_environ(host='other-cluster'), 'runtime PostgreSQL endpoint'),
        (_cloud_config(), _operator_environ(port=6432), 'runtime PostgreSQL endpoint'),
    ],
)
def test_operator_url_rejects_unsafe_configuration(config: dict, environ: dict[str, str], message: str) -> None:
    with pytest.raises(release_migration.CloudReleaseMigrationConfigurationError, match=message) as exc_info:
        release_migration._operator_database_url(config, environ=environ)
    assert 'operator-password' not in str(exc_info.value)


@pytest.mark.asyncio
async def test_release_migration_disposes_operator_engine_on_failure(monkeypatch) -> None:
    engine = SimpleNamespace(dispose=AsyncMock())
    manager = SimpleNamespace(
        db=SimpleNamespace(engine=engine),
        initialize=AsyncMock(side_effect=RuntimeError('migration failed')),
        shutdown=AsyncMock(side_effect=engine.dispose),
    )

    def manager_factory(*args, **kwargs):
        del args, kwargs
        return manager

    monkeypatch.setattr(release_migration, 'PersistenceManager', manager_factory)
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data=_cloud_config()),
        logger=logging.getLogger('release-migration-disposal-test'),
        persistence_mgr=None,
    )

    with pytest.raises(RuntimeError, match='migration failed'):
        await release_migration.run_cloud_release_migration(ap, environ=_operator_environ())

    assert ap.persistence_mgr is manager
    manager.shutdown.assert_awaited_once()
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_release_mode_rejects_sqlite_before_schema_changes(tmp_path, monkeypatch) -> None:
    from langbot.pkg.persistence import mgr as persistence_mgr_module
    from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager

    monkeypatch.setattr(persistence_mgr_module.database, 'preregistered_managers', [SQLiteDatabaseManager])
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'use': 'sqlite',
                    'sqlite': {'path': str(tmp_path / 'must-not-migrate.db')},
                }
            }
        ),
        logger=logging.getLogger('release-migration-sqlite-rejection-test'),
    )
    manager = PersistenceManager(ap, mode=PersistenceMode.RELEASE_MIGRATION)
    with pytest.raises(RuntimeError, match='requires PostgreSQL'):
        await manager.initialize()
    await manager.get_db_engine().dispose()

    engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path / "must-not-migrate.db"}')
    try:
        assert sqlalchemy.inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def _config_with(**overrides) -> dict:
    cfg = copy.deepcopy(_cloud_config())
    for key, value in overrides.items():
        parts = key.split('__')
        target = cfg
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
    return cfg


def test_operator_url_accepts_all_supported_pgvector_dimensions_and_runtime_url_form() -> None:
    cfg = _config_with(vdb__pgvector__allowed_dimensions=sorted(SUPPORTED_PGVECTOR_DIMENSIONS))
    cfg['database']['postgresql'] = {
        'url': 'postgresql+asyncpg://langbot_runtime:runtime-secret@RUNTIME-DB/langbot',
    }
    url = release_migration._operator_database_url(cfg, environ=_operator_environ(host='runtime-db', port=5432))

    assert url.drivername == 'postgresql+asyncpg'
    assert url.host == 'runtime-db'
    assert url.port == 5432
    assert url.username == 'langbot_migrator'
    assert url.database == 'langbot'


@pytest.mark.parametrize(
    'bad_dimensions',
    [
        None,
        [],
        384,
        '384',
        (384,),
        [True],
        [384, False],
        ['384'],
        [384.0],
        [256],
        [384, 4096],
        [1535],
    ],
)
def test_operator_url_rejects_unsupported_or_malformed_pgvector_dimensions(bad_dimensions) -> None:
    cfg = _config_with(vdb__pgvector__allowed_dimensions=bad_dimensions)
    with pytest.raises(
        release_migration.CloudReleaseMigrationConfigurationError,
        match='pgvector dimensions are outside the release-created index set',
    ):
        release_migration._operator_database_url(cfg, environ=_operator_environ())


@pytest.mark.parametrize(
    ('config', 'environ', 'message'),
    [
        (_config_with(database__postgresql=None), _operator_environ(), 'runtime PostgreSQL configuration is missing'),
        (_config_with(database__cloud_migration='bad'), _operator_environ(), 'cloud_migration must be a mapping'),
        (
            _config_with(database__cloud_migration={'operator_dsn_env': 'lowercase_env'}),
            _operator_environ(),
            'uppercase environment variable',
        ),
        (
            _config_with(database__cloud_migration={'operator_dsn_env': '1BAD_ENV'}),
            _operator_environ(),
            'uppercase environment variable',
        ),
        (
            _config_with(database__cloud_migration={'operator_dsn_env': 123}),
            _operator_environ(),
            'uppercase environment variable',
        ),
        (
            _cloud_config(),
            {'TEST_LANGBOT_OPERATOR_DSN': 'mysql://langbot_migrator:secret@runtime-db:5432/langbot'},
            'valid PostgreSQL asyncpg options',
        ),
        (
            _cloud_config(),
            {'TEST_LANGBOT_OPERATOR_DSN': 'postgresql://langbot_migrator:secret@runtime-db:70000/langbot'},
            'operator PostgreSQL host or port is invalid',
        ),
        (
            _cloud_config(),
            {'TEST_LANGBOT_OPERATOR_DSN': 'postgresql://langbot_migrator:secret@/langbot'},
            'operator PostgreSQL host or port is invalid',
        ),
        (
            _cloud_config(),
            {'TEST_LANGBOT_OPERATOR_DSN': 'postgresql://:secret@runtime-db:5432/langbot'},
            'operator DSN must include a user, host, and database',
        ),
        (
            _cloud_config(),
            {'TEST_LANGBOT_OPERATOR_DSN': 'postgresql://langbot_migrator:secret@runtime-db:5432/'},
            'operator DSN must include a user, host, and database',
        ),
        (
            _config_with(database__postgresql={'url': 12345}),
            _operator_environ(),
            'runtime PostgreSQL URL must be a string',
        ),
        (
            _config_with(database__postgresql={'url': 'not a url :// :::'}),
            _operator_environ(),
            'runtime PostgreSQL URL is invalid',
        ),
        (
            _config_with(database__postgresql={'url': 'sqlite:///tmp/langbot.db'}),
            _operator_environ(),
            'runtime database URL must use PostgreSQL',
        ),
        (
            _config_with(database__postgresql={'url': 'postgresql://langbot_runtime:pw@/langbot'}),
            _operator_environ(),
            'Cloud runtime PostgreSQL host or port is invalid',
        ),
        (
            _config_with(
                database__postgresql={'host': '', 'port': 5432, 'user': 'langbot_runtime', 'database': 'langbot'}
            ),
            _operator_environ(),
            'user, host, port, and database are required',
        ),
        (
            _config_with(
                database__postgresql={
                    'host': 'runtime-db',
                    'port': True,
                    'user': 'langbot_runtime',
                    'database': 'langbot',
                }
            ),
            _operator_environ(),
            'user, host, port, and database are required',
        ),
        (
            _config_with(
                database__postgresql={
                    'host': 'runtime-db',
                    'port': 70000,
                    'user': 'langbot_runtime',
                    'database': 'langbot',
                }
            ),
            _operator_environ(),
            'user, host, port, and database are required',
        ),
        (_config_with(vdb={'use': 'chroma'}), _operator_environ(), 'requires vdb.use=pgvector'),
        (
            _config_with(vdb__pgvector={'use_business_database': False, 'allowed_dimensions': [384]}),
            _operator_environ(),
            'use_business_database=true',
        ),
        (
            _config_with(vdb__pgvector={'use_business_database': 'true', 'allowed_dimensions': [384]}),
            _operator_environ(),
            'use_business_database=true',
        ),
    ],
)
def test_operator_url_rejects_additional_invalid_boundaries(
    config: dict,
    environ: dict[str, str],
    message: str,
) -> None:
    with pytest.raises(release_migration.CloudReleaseMigrationConfigurationError, match=message):
        release_migration._operator_database_url(config, environ=environ)


def test_url_endpoint_rejects_non_integer_and_out_of_range_ports() -> None:
    bad_port_url = SimpleNamespace(host='runtime-db', port=70000)
    with pytest.raises(release_migration.CloudReleaseMigrationConfigurationError, match='host or port is invalid'):
        release_migration._url_endpoint(bad_port_url, label='Test')  # type: ignore[arg-type]

    bool_port_url = SimpleNamespace(host='runtime-db', port=True)
    with pytest.raises(release_migration.CloudReleaseMigrationConfigurationError, match='host or port is invalid'):
        release_migration._url_endpoint(bool_port_url, label='Test')  # type: ignore[arg-type]

    class RaisingPortUrl:
        host = 'runtime-db'

        @property
        def port(self):
            raise ValueError('bad port')

    with pytest.raises(release_migration.CloudReleaseMigrationConfigurationError, match='host or port is invalid'):
        release_migration._url_endpoint(RaisingPortUrl(), label='Test')  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_run_cloud_release_migration_uses_os_environ_and_shuts_down_on_success(monkeypatch) -> None:
    events: list[str] = []
    captured: dict = {}

    class StubPersistenceManager:
        def __init__(self, ap, *, mode, database_url):
            captured['ap'] = ap
            captured['mode'] = mode
            captured['database_url'] = database_url
            events.append('construct')

        async def initialize(self) -> None:
            events.append('initialize')

        async def shutdown(self) -> None:
            events.append('shutdown')

    monkeypatch.setenv('TEST_LANGBOT_OPERATOR_DSN', _operator_environ()['TEST_LANGBOT_OPERATOR_DSN'])
    monkeypatch.setattr(release_migration, 'PersistenceManager', StubPersistenceManager)

    logger = MagicMock()
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data=_cloud_config()),
        logger=logger,
        persistence_mgr=None,
    )

    await release_migration.run_cloud_release_migration(ap)

    assert events == ['construct', 'initialize', 'shutdown']
    assert captured['ap'] is ap
    assert captured['mode'] is PersistenceMode.RELEASE_MIGRATION
    assert captured['database_url'].drivername == 'postgresql+asyncpg'
    assert captured['database_url'].username == 'langbot_migrator'
    assert ap.persistence_mgr is not None
    logger.info.assert_called_once_with(
        'Cloud PostgreSQL release migration reached and validated the exact release head.'
    )


@pytest.mark.asyncio
async def test_run_cloud_release_migration_rejects_bad_config_before_constructing_manager(monkeypatch) -> None:
    constructed = False

    def fail_if_called(*args, **kwargs):
        nonlocal constructed
        constructed = True
        raise AssertionError('PersistenceManager must not be constructed on invalid config')

    monkeypatch.setattr(release_migration, 'PersistenceManager', fail_if_called)
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(data=_config_with(vdb__pgvector__allowed_dimensions=[999])),
        logger=MagicMock(),
        persistence_mgr=None,
    )

    with pytest.raises(
        release_migration.CloudReleaseMigrationConfigurationError,
        match='pgvector dimensions are outside the release-created index set',
    ):
        await release_migration.run_cloud_release_migration(ap, environ=_operator_environ())

    assert constructed is False
    assert ap.persistence_mgr is None


@pytest.mark.asyncio
async def test_run_cloud_release_migration_from_config_orchestrates_real_app_in_strict_order(monkeypatch) -> None:
    loop = asyncio.get_running_loop()
    events: list[str] = []
    seen_apps: list[core_app.Application] = []
    seen_manager_args: dict = {}

    class StubLoadConfigStage:
        async def run(self, ap: core_app.Application) -> None:
            assert isinstance(ap, core_app.Application)
            assert ap.event_loop is loop
            seen_apps.append(ap)
            ap.instance_config = SimpleNamespace(data=_cloud_config())
            events.append('load_config')

    class StubSetupLoggerStage:
        async def run(self, ap: core_app.Application) -> None:
            assert ap is seen_apps[0]
            ap.logger = MagicMock()
            events.append('setup_logger')

    class StubPersistenceManager:
        def __init__(self, ap: core_app.Application, *, mode: PersistenceMode, database_url: sqlalchemy.engine.URL):
            assert ap is seen_apps[0]
            seen_manager_args['mode'] = mode
            seen_manager_args['database_url'] = database_url
            events.append('manager_init')

        async def initialize(self) -> None:
            events.append('initialize')

        async def shutdown(self) -> None:
            events.append('shutdown')

    monkeypatch.setenv('TEST_LANGBOT_OPERATOR_DSN', _operator_environ()['TEST_LANGBOT_OPERATOR_DSN'])
    monkeypatch.setattr(core_release_migration, 'LoadConfigStage', StubLoadConfigStage)
    monkeypatch.setattr(core_release_migration, 'SetupLoggerStage', StubSetupLoggerStage)
    monkeypatch.setattr(release_migration, 'PersistenceManager', StubPersistenceManager)

    await core_release_migration.run_cloud_release_migration_from_config(loop)

    assert events == ['load_config', 'setup_logger', 'manager_init', 'initialize', 'shutdown']
    assert seen_manager_args['mode'] is PersistenceMode.RELEASE_MIGRATION
    assert seen_manager_args['database_url'].drivername == 'postgresql+asyncpg'
    assert seen_manager_args['database_url'].username == 'langbot_migrator'
    seen_apps[0].logger.info.assert_called_once()


@pytest.mark.asyncio
async def test_run_cloud_release_migration_from_config_with_real_load_config_stage(tmp_path, monkeypatch) -> None:
    config_dir = tmp_path / 'data'
    (config_dir / 'labels').mkdir(parents=True)
    (config_dir / 'metadata').mkdir(parents=True)
    config_payload = _cloud_config()
    config_payload['system'] = {'instance_id': 'inst-release-test'}
    (config_dir / 'config.yaml').write_text(yaml.safe_dump(config_payload), encoding='utf-8')

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('TEST_LANGBOT_OPERATOR_DSN', _operator_environ()['TEST_LANGBOT_OPERATOR_DSN'])

    saved_instance_id = constants.instance_id
    saved_edition = constants.edition
    saved_create_ts = constants.instance_create_ts

    captured: dict = {}

    class StubSetupLoggerStage:
        async def run(self, ap: core_app.Application) -> None:
            captured['ap'] = ap
            ap.logger = MagicMock()

    class StubPersistenceManager:
        def __init__(self, ap: core_app.Application, *, mode: PersistenceMode, database_url: sqlalchemy.engine.URL):
            captured['mode'] = mode
            captured['database_url'] = database_url

        async def initialize(self) -> None:
            captured['initialized'] = True

        async def shutdown(self) -> None:
            captured['shutdown'] = True

    monkeypatch.setattr(core_release_migration, 'SetupLoggerStage', StubSetupLoggerStage)
    monkeypatch.setattr(release_migration, 'PersistenceManager', StubPersistenceManager)

    loop = asyncio.get_running_loop()
    previous_executor = getattr(loop, '_default_executor', None)
    loop._default_executor = None  # type: ignore[attr-defined]
    try:
        await core_release_migration.run_cloud_release_migration_from_config(loop)
        assert captured['mode'] is PersistenceMode.RELEASE_MIGRATION
        assert captured['database_url'].drivername == 'postgresql+asyncpg'
        assert captured['database_url'].username == 'langbot_migrator'
        assert captured['database_url'].host == 'runtime-db'
        assert captured['initialized'] is True
        assert captured['shutdown'] is True
    finally:
        created_executor = getattr(loop, '_default_executor', None)
        if created_executor is not None and created_executor is not previous_executor:
            created_executor.shutdown(wait=True)
        loop._default_executor = previous_executor  # type: ignore[attr-defined]
        constants.instance_id = saved_instance_id
        constants.edition = saved_edition
        constants.instance_create_ts = saved_create_ts


@pytest.mark.asyncio
async def test_run_cloud_release_migration_from_config_propagates_failures_without_swallowing(monkeypatch) -> None:
    loop = asyncio.get_running_loop()

    # 1. LoadConfigStage failure stops before SetupLoggerStage and PersistenceManager.
    logger_called = False
    manager_called = False

    class FailingLoadConfigStage:
        async def run(self, ap: core_app.Application) -> None:
            raise RuntimeError('config load boom')

    class RecordingSetupLoggerStage:
        async def run(self, ap: core_app.Application) -> None:
            nonlocal logger_called
            logger_called = True
            ap.logger = MagicMock()

    class RecordingPersistenceManager:
        def __init__(self, *args, **kwargs):
            nonlocal manager_called
            manager_called = True

    monkeypatch.setattr(core_release_migration, 'LoadConfigStage', FailingLoadConfigStage)
    monkeypatch.setattr(core_release_migration, 'SetupLoggerStage', RecordingSetupLoggerStage)
    monkeypatch.setattr(release_migration, 'PersistenceManager', RecordingPersistenceManager)

    with pytest.raises(RuntimeError, match='config load boom'):
        await core_release_migration.run_cloud_release_migration_from_config(loop)
    assert logger_called is False
    assert manager_called is False

    # 2. SetupLoggerStage failure stops before PersistenceManager.
    class OkLoadConfigStage:
        async def run(self, ap: core_app.Application) -> None:
            ap.instance_config = SimpleNamespace(data=_cloud_config())

    class FailingSetupLoggerStage:
        async def run(self, ap: core_app.Application) -> None:
            raise RuntimeError('logger setup boom')

    monkeypatch.setattr(core_release_migration, 'LoadConfigStage', OkLoadConfigStage)
    monkeypatch.setattr(core_release_migration, 'SetupLoggerStage', FailingSetupLoggerStage)

    with pytest.raises(RuntimeError, match='logger setup boom'):
        await core_release_migration.run_cloud_release_migration_from_config(loop)
    assert manager_called is False

    # 3. Invalid pgvector dimensions loaded from config raise before PersistenceManager is constructed.
    class BadDimensionsLoadConfigStage:
        async def run(self, ap: core_app.Application) -> None:
            ap.instance_config = SimpleNamespace(data=_config_with(vdb__pgvector__allowed_dimensions=[128]))

    monkeypatch.setenv('TEST_LANGBOT_OPERATOR_DSN', _operator_environ()['TEST_LANGBOT_OPERATOR_DSN'])
    monkeypatch.setattr(core_release_migration, 'LoadConfigStage', BadDimensionsLoadConfigStage)
    monkeypatch.setattr(core_release_migration, 'SetupLoggerStage', RecordingSetupLoggerStage)

    with pytest.raises(
        release_migration.CloudReleaseMigrationConfigurationError,
        match='pgvector dimensions are outside the release-created index set',
    ):
        await core_release_migration.run_cloud_release_migration_from_config(loop)
    assert logger_called is True
    assert manager_called is False

    # 4. PersistenceManager.initialize failure still shuts down and propagates original error.
    shutdown_called = False

    class FailingPersistenceManager:
        def __init__(self, ap: core_app.Application, *, mode: PersistenceMode, database_url: sqlalchemy.engine.URL):
            del ap, mode, database_url

        async def initialize(self) -> None:
            raise RuntimeError('release head validation failed')

        async def shutdown(self) -> None:
            nonlocal shutdown_called
            shutdown_called = True

    monkeypatch.setattr(core_release_migration, 'LoadConfigStage', OkLoadConfigStage)
    monkeypatch.setattr(release_migration, 'PersistenceManager', FailingPersistenceManager)

    with pytest.raises(RuntimeError, match='release head validation failed'):
        await core_release_migration.run_cloud_release_migration_from_config(loop)
    assert shutdown_called is True


def test_persistence_manager_constructor_validates_mode_and_database_url() -> None:
    ap = SimpleNamespace()
    valid_url = sqlalchemy.engine.make_url('postgresql+asyncpg://migrator:pw@db:5432/langbot')

    with pytest.raises(TypeError, match='trusted PersistenceMode'):
        PersistenceManager(ap, mode='release_migration')  # type: ignore[arg-type]

    with pytest.raises(ValueError, match='reserved for the release migration process'):
        PersistenceManager(ap, mode=PersistenceMode.OSS_COMPAT, database_url=valid_url)

    with pytest.raises(ValueError, match='reserved for the release migration process'):
        PersistenceManager(ap, mode=PersistenceMode.CLOUD_RUNTIME, database_url=valid_url)

    with pytest.raises(TypeError, match='parsed SQLAlchemy URL'):
        PersistenceManager(
            ap,
            mode=PersistenceMode.RELEASE_MIGRATION,
            database_url='postgresql+asyncpg://migrator:pw@db:5432/langbot',  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match='must use postgresql\\+asyncpg'):
        PersistenceManager(
            ap,
            mode=PersistenceMode.RELEASE_MIGRATION,
            database_url=sqlalchemy.engine.make_url('postgresql://migrator:pw@db:5432/langbot'),
        )

    mgr = PersistenceManager(ap, mode=PersistenceMode.RELEASE_MIGRATION, database_url=valid_url)
    assert mgr.mode is PersistenceMode.RELEASE_MIGRATION
    assert mgr._database_url_override == valid_url


@pytest.mark.asyncio
async def test_persistence_manager_initialize_shutdown_and_advisory_lock_boundaries(tmp_path, monkeypatch) -> None:
    from langbot.pkg.persistence import mgr as persistence_mgr_module
    from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager

    # Unsupported database type raises RuntimeError.
    ap_unknown = SimpleNamespace(
        instance_config=SimpleNamespace(data={'database': {'use': 'oracle'}}),
        logger=logging.getLogger('test-pm-unknown'),
    )
    mgr_unknown = PersistenceManager(ap_unknown)
    with pytest.raises(RuntimeError, match="Unsupported database type: 'oracle'"):
        await mgr_unknown.initialize()
    await mgr_unknown.shutdown()

    # CLOUD_RUNTIME rejects SQLite before running runtime validation.
    monkeypatch.setattr(persistence_mgr_module.database, 'preregistered_managers', [SQLiteDatabaseManager])
    ap_cloud = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={'database': {'use': 'sqlite', 'sqlite': {'path': str(tmp_path / 'cloud-reject.db')}}}
        ),
        logger=logging.getLogger('test-pm-cloud-sqlite'),
    )
    mgr_cloud = PersistenceManager(ap_cloud, mode=PersistenceMode.CLOUD_RUNTIME)
    with pytest.raises(RuntimeError, match='cloud_runtime persistence mode requires PostgreSQL'):
        await mgr_cloud.initialize()
    await mgr_cloud.shutdown()

    # _release_migration_lock rejects non-PostgreSQL engine.
    sqlite_engine = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
    mgr_lock = PersistenceManager(SimpleNamespace(logger=MagicMock()), mode=PersistenceMode.RELEASE_MIGRATION)
    mgr_lock.db = SimpleNamespace(get_engine=lambda: sqlite_engine)
    with pytest.raises(RuntimeError, match='advisory lock requires PostgreSQL'):
        async with mgr_lock._release_migration_lock():
            pass

    # _release_migration_lock handles happy path, busy lock, and lost unlock ownership.
    def _pg_engine_with_scalars(results: list[bool]):
        calls: list[tuple[str, dict]] = []
        iterator = iter(results)

        class FakeConn:
            async def scalar(self, stmt, params):
                calls.append((str(stmt), params))
                return next(iterator)

        class FakeConnectCtx:
            async def __aenter__(self):
                return FakeConn()

            async def __aexit__(self, exc_type, exc, tb):
                return None

        return SimpleNamespace(dialect=SimpleNamespace(name='postgresql'), connect=lambda: FakeConnectCtx()), calls

    pg_ok, calls_ok = _pg_engine_with_scalars([True, True])
    mgr_lock.db = SimpleNamespace(get_engine=lambda: pg_ok)
    entered = False
    async with mgr_lock._release_migration_lock():
        entered = True
    assert entered is True
    assert calls_ok == [
        ('SELECT pg_try_advisory_lock(:lock_id)', {'lock_id': _RELEASE_MIGRATION_ADVISORY_LOCK_ID}),
        ('SELECT pg_advisory_unlock(:lock_id)', {'lock_id': _RELEASE_MIGRATION_ADVISORY_LOCK_ID}),
    ]

    pg_busy, _ = _pg_engine_with_scalars([False])
    mgr_lock.db = SimpleNamespace(get_engine=lambda: pg_busy)
    with pytest.raises(RuntimeError, match='already holds the advisory lock'):
        async with mgr_lock._release_migration_lock():
            pass

    pg_lost, _ = _pg_engine_with_scalars([True, False])
    mgr_lock.db = SimpleNamespace(get_engine=lambda: pg_lost)
    with pytest.raises(RuntimeError, match='advisory lock ownership was lost'):
        async with mgr_lock._release_migration_lock():
            pass
