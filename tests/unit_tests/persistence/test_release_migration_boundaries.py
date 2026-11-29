"""Characterize the inclusive PostgreSQL port range accepted by cloud release migration."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from langbot.pkg.persistence import release_migration


def _config(*, runtime_port: int) -> dict:
    return {
        'database': {
            'use': 'postgresql',
            'postgresql': {
                'host': 'runtime-db',
                'port': runtime_port,
                'user': 'langbot_runtime',
                'password': 'runtime-secret',
                'database': 'langbot',
            },
            'cloud_migration': {'operator_dsn_env': 'TEST_LANGBOT_OPERATOR_DSN'},
        },
        'vdb': {
            'use': 'pgvector',
            'pgvector': {
                'use_business_database': True,
                'allowed_dimensions': [384, 1536],
            },
        },
    }


def _environ(*, port: int) -> dict[str, str]:
    return {'TEST_LANGBOT_OPERATOR_DSN': f'postgresql://langbot_migrator:pw@runtime-db:{port}/langbot'}


@pytest.mark.parametrize('port', [1, 65535])
def test_runtime_and_operator_endpoint_accept_the_whole_valid_port_range(port: int) -> None:
    url = release_migration._operator_database_url(_config(runtime_port=port), environ=_environ(port=port))
    assert url.port == port


@pytest.mark.parametrize('port', [0, 65536])
def test_runtime_port_rejects_values_outside_the_valid_range(port: int) -> None:
    with pytest.raises(
        release_migration.CloudReleaseMigrationConfigurationError,
        match='Cloud runtime PostgreSQL user, host, port, and database are required',
    ):
        release_migration._operator_database_url(_config(runtime_port=port), environ=_environ(port=5432))


def test_operator_endpoint_uses_the_default_port_when_none_is_present() -> None:
    assert release_migration._url_endpoint(SimpleNamespace(host='runtime-db', port=0), label='Test') == (
        'runtime-db',
        5432,
    )
    assert release_migration._url_endpoint(SimpleNamespace(host='runtime-db', port=None), label='Test') == (
        'runtime-db',
        5432,
    )


def test_operator_endpoint_rejects_a_port_above_the_valid_range() -> None:
    with pytest.raises(
        release_migration.CloudReleaseMigrationConfigurationError,
        match='Test PostgreSQL host or port is invalid',
    ):
        release_migration._url_endpoint(SimpleNamespace(host='runtime-db', port=65536), label='Test')
