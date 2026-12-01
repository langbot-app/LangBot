"""Deterministic checks for persistence, configuration, and utility hardening."""

from __future__ import annotations

import stat
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from langbot.pkg.config.impls.json import JSONConfigFile
from langbot.pkg.config.impls.yaml import YAMLConfigFile
from langbot.pkg.persistence import alembic_runner
from langbot.pkg.persistence import mgr as persistence_mgr
from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager
from langbot.pkg.utils.proxy import ProxyManager
from langbot.pkg.utils.version import VersionManager


@pytest.mark.asyncio
@pytest.mark.parametrize('config_type', [JSONConfigFile, YAMLConfigFile])
async def test_config_files_are_owner_only_on_create_and_save(config_type, tmp_path):
    path = tmp_path / f'config.{"json" if config_type is JSONConfigFile else "yaml"}'
    config = config_type(str(path), template_data={'secret': 'value'})

    assert await config.load() == {'secret': 'value'}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    path.chmod(0o644)
    await config.save({'secret': 'updated'})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
@pytest.mark.parametrize('config_type', [JSONConfigFile, YAMLConfigFile])
async def test_config_load_without_template_does_not_iterate_none(config_type, tmp_path):
    path = tmp_path / 'config'
    path.write_text('{}', encoding='utf-8')

    assert await config_type(str(path)).load() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('config_type', 'content', 'message'),
    [
        (JSONConfigFile, '[]', 'JSON object'),
        (YAMLConfigFile, '- item', 'YAML mapping'),
        (YAMLConfigFile, '', 'YAML mapping'),
    ],
)
async def test_config_load_rejects_non_mapping_documents(config_type, content, message, tmp_path):
    path = tmp_path / 'config'
    path.write_text(content, encoding='utf-8')

    with pytest.raises(ValueError, match=message):
        await config_type(str(path)).load(completion=False)


@pytest.mark.asyncio
async def test_yaml_config_uses_safe_loader_for_python_tags(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('!!python/tuple [1, 2]\n', encoding='utf-8')

    with pytest.raises(Exception, match='Syntax error'):
        await YAMLConfigFile(str(path)).load(completion=False)


@pytest.mark.asyncio
async def test_sqlite_manager_preserves_special_path_and_restricts_database_file(tmp_path):
    path = tmp_path / 'database?part.sqlite'
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': {'path': str(path)}}}))
    manager = SQLiteDatabaseManager(app)

    await manager.initialize()
    try:
        assert path.exists()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert manager.engine.url.database == str(path)
    finally:
        await manager.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('sqlite_config', [None, [], {'path': ''}, {'path': 123}])
async def test_sqlite_manager_rejects_malformed_configuration(sqlite_config):
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': sqlite_config}}))

    with pytest.raises(ValueError, match='database.sqlite'):
        await SQLiteDatabaseManager(app).initialize()


@pytest.mark.asyncio
async def test_persistence_migration_log_does_not_echo_exception_secrets(monkeypatch):
    logger = Mock()
    engine = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
    manager = persistence_mgr.PersistenceManager(SimpleNamespace(logger=logger))
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    monkeypatch.setattr(
        alembic_runner,
        'get_alembic_current',
        Mock(side_effect=RuntimeError('password=operator-super-secret')),
    )

    with pytest.raises(RuntimeError, match='operator-super-secret'):
        await manager._run_alembic_migrations()

    assert 'operator-super-secret' not in str(logger.error.call_args)


def test_alembic_runner_builds_credential_safe_postgresql_url():
    builder = getattr(alembic_runner, '_database_url_from_config', None)
    if builder is None:
        pytest.skip('credential-safe URL builder is unavailable on the unpatched base')

    url = builder(
        {
            'database': {
                'use': 'postgresql',
                'postgresql': {
                    'user': 'runtime',
                    'password': 'p@ss:/?#word',
                    'host': 'db.internal',
                    'port': 5432,
                    'database': 'langbot',
                },
            }
        }
    )

    assert url.drivername == 'postgresql+asyncpg'
    assert url.password == 'p@ss:/?#word'
    assert url.host == 'db.internal'


@pytest.mark.asyncio
async def test_proxy_manager_accepts_missing_proxy_section(monkeypatch):
    for name in ('HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy'):
        monkeypatch.delenv(name, raising=False)
    app = SimpleNamespace(instance_config=SimpleNamespace(data={}))

    manager = ProxyManager(app)
    await manager.initialize()

    assert manager.get_forward_proxies() == {'http://': None, 'https://': None}


@pytest.mark.asyncio
async def test_proxy_manager_rejects_malformed_proxy_section(monkeypatch):
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'proxy': []}))

    with pytest.raises(ValueError, match='proxy configuration'):
        await ProxyManager(app).initialize()


@pytest.mark.asyncio
async def test_proxy_manager_rejects_non_string_proxy_url():
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'proxy': {'http': 8080}}))

    with pytest.raises(ValueError, match='proxy.http'):
        await ProxyManager(app).initialize()


def test_version_comparison_rejects_lower_and_malformed_versions():
    manager = VersionManager(SimpleNamespace())

    assert manager._is_newer('4.10.0', '4.11.9') is False
    assert manager._is_newer('4.bad.0', '4.11.9') is False
    assert manager._is_newer('4.12.0', '4.11.9') is True


@pytest.mark.asyncio
async def test_version_lookup_does_not_log_proxy_credentials(monkeypatch):
    logger = Mock()
    app = SimpleNamespace(proxy_mgr=SimpleNamespace(get_forward_proxies=lambda: {}), logger=logger)
    manager = VersionManager(app)
    monkeypatch.setattr(
        'langbot.pkg.utils.version.requests.get',
        Mock(side_effect=RuntimeError('proxy http://user:password@example.test:8080 failed')),
    )

    assert await manager.get_release_list() == []
    assert 'password' not in str(logger.warning.call_args)
