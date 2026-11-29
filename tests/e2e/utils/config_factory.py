"""E2E test configuration factory.

Generates minimal config.yaml for testing LangBot startup without external dependencies.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import yaml


def parse_postgresql_url(value: str) -> dict:
    """Parse the supported regression PostgreSQL DSN into Core config fields."""
    if not isinstance(value, str) or not value:
        raise ValueError('PostgreSQL database URL must be a non-empty string')
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {'postgresql', 'postgresql+asyncpg'}:
            raise ValueError('database URL must use postgresql or postgresql+asyncpg')
        if parsed.fragment:
            raise ValueError('database URL contains an invalid fragment')
        host = parsed.hostname
        user = unquote(parsed.username or '')
        password = unquote(parsed.password or '')
        if not parsed.path.startswith('/') or parsed.path.count('/') != 1:
            raise ValueError('database URL must contain exactly one database path segment')
        database = unquote(parsed.path[1:])
        port = 5432 if parsed.port is None else parsed.port
        query = parse_qs(parsed.query, keep_blank_values=True)
        sslmode = query.get('sslmode', [None])[-1]
        ssl = query.get('ssl', [None])[-1]
        if sslmode is not None and ssl is not None and ssl != sslmode:
            raise ValueError('database URL cannot specify conflicting ssl and sslmode options')
    except (TypeError, ValueError) as exc:
        raise ValueError(f'Invalid PostgreSQL database URL: {exc}') from None
    if not host or not user or not database or '/' in database or any(character.isspace() for character in database):
        raise ValueError('PostgreSQL database URL must include host, user, and database')
    if not 1 <= port <= 65535:
        raise ValueError('PostgreSQL database URL port must be between 1 and 65535')
    return {
        'url': value,
        'host': host,
        'port': port,
        'user': user,
        'password': password,
        'database': database,
    }


def create_minimal_config(tmpdir: Path, port: int = 15300, database_url: str | None = None) -> Path:
    """Create minimal config.yaml for E2E testing.

    Uses embedded databases (SQLite, Chroma) to avoid external dependencies.
    Config is created at tmpdir/data/config.yaml (LangBot expects this location).
    """
    # LangBot expects config at data/config.yaml
    data_dir = tmpdir / 'data'
    data_dir.mkdir(parents=True, exist_ok=True)

    database_url = database_url if database_url is not None else os.environ.get('LANGBOT_REGRESSION_DATABASE_URL')
    postgresql = (
        parse_postgresql_url(database_url)
        if database_url is not None
        else {
            'host': '127.0.0.1',
            'port': 5432,
            'user': 'postgres',
            'password': 'postgres',
            'database': 'postgres',
        }
    )
    config = {
        'api': {
            'port': port,
            'webhook_prefix': f'http://127.0.0.1:{port}',
            'extra_webhook_prefix': '',
        },
        'command': {
            'enable': True,
            'prefix': ['!', '!'],
            'privilege': {},
        },
        'concurrency': {
            'pipeline': 20,
            'session': 1,
        },
        'proxy': {
            'http': '',
            'https': '',
        },
        'system': {
            'instance_id': '',
            'edition': 'community',
            'recovery_key': '',
            'allow_modify_login_info': True,
            'disabled_adapters': [],
            'limitation': {
                'max_bots': -1,
                'max_pipelines': -1,
                'max_extensions': -1,
            },
            'task_retention': {
                'completed_limit': 200,
            },
            'jwt': {
                'expire': 604800,
                'secret': 'e2e-test-secret-key',
            },
        },
        'database': {
            'use': 'postgresql' if database_url is not None else 'sqlite',
            'sqlite': {
                'path': str(tmpdir / 'data' / 'langbot.db'),
            },
            'postgresql': postgresql,
        },
        'vdb': {
            'use': 'chroma',  # Chroma is embedded, no external dependency
            'chroma': {
                'path': str(tmpdir / 'chroma'),
            },
            'qdrant': {
                'url': '',
                'host': 'localhost',
                'port': 6333,
                'api_key': '',
            },
            'seekdb': {
                'mode': 'embedded',
                'path': str(tmpdir / 'seekdb'),
                'database': 'langbot',
                'host': 'localhost',
                'port': 2881,
                'user': 'root',
                'password': '',
                'tenant': '',
            },
            'milvus': {
                'uri': 'http://127.0.0.1:19530',
                'token': '',
                'db_name': '',
            },
            'pgvector': {
                'host': '127.0.0.1',
                'port': 5433,
                'database': 'langbot',
                'user': 'postgres',
                'password': 'postgres',
            },
            'valkey_search': {
                'host': 'localhost',
                'port': 6379,
                'db': 0,
                'password': '',
                'username': '',
                'tls': False,
                'index_algorithm': 'HNSW',
                'distance_metric': 'COSINE',
                'request_timeout': 5000,
            },
        },
        'storage': {
            'use': 'local',
            'cleanup': {
                'enabled': False,  # Disable cleanup for tests
                'check_interval_hours': 1,
                'uploaded_file_retention_days': 7,
                'log_retention_days': 3,
            },
            'local': {
                'path': str(tmpdir / 'storage'),
            },
            's3': {
                'endpoint_url': '',
                'access_key_id': '',
                'secret_access_key': '',
                'region': 'us-east-1',
                'bucket': 'langbot-storage',
            },
        },
        'plugin': {
            'enable': False,  # Disable plugin system for minimal startup
            'runtime_ws_url': '',
            'enable_marketplace': False,
            'display_plugin_debug_url': '',
            'binary_storage': {
                'max_value_bytes': 10485760,
            },
        },
        'monitoring': {
            'auto_cleanup': {
                'enabled': False,  # Disable cleanup for tests
                'retention_days': 30,
                'check_interval_hours': 1,
                'delete_batch_size': 1000,
            },
        },
        'box': {
            'enabled': False,
            'backend': 'local',
            'runtime': {
                'endpoint': '',
            },
            'local': {
                'profile': 'default',
                'image': '',
                'host_root': str(tmpdir / 'box'),
                'default_workspace': '',
                'skills_root': 'skills',
                'allowed_mount_roots': [str(tmpdir / 'box'), '/tmp'],
                'workspace_quota_mb': None,
            },
            'e2b': {
                'api_key': '',
                'api_url': '',
                'template': '',
            },
        },
        'space': {
            'url': 'https://space.langbot.app',
            'models_gateway_api_url': 'https://api.langbot.cloud/v1',
            'oauth_authorize_url': 'https://space.langbot.app/auth/authorize',
            'disable_models_service': True,  # Disable external services
            'disable_telemetry': True,  # Disable telemetry for tests
        },
        'provider': {},  # Empty providers - minimal startup
        'llm': [],  # Empty LLM models
    }

    # Ensure data directory exists (LangBot expects config at data/config.yaml)
    data_dir = tmpdir / 'data'
    data_dir.mkdir(parents=True, exist_ok=True)

    # Write config to data/config.yaml (LangBot's expected location)
    config_path = data_dir / 'config.yaml'
    with open(config_path, 'w', encoding='utf-8') as f:
        yaml.dump(config, f, default_flow_style=False)

    return config_path


def create_test_directories(tmpdir: Path) -> dict[str, Path]:
    """Create necessary directories for LangBot testing."""
    directories = {
        'data': tmpdir / 'data',
        'labels': tmpdir / 'data' / 'labels',
        'metadata': tmpdir / 'data' / 'metadata',
        'logs': tmpdir / 'logs',
        'data_logs': tmpdir / 'data' / 'logs',
        'storage': tmpdir / 'storage',
        'box': tmpdir / 'box',
        'chroma': tmpdir / 'chroma',
    }

    for path in directories.values():
        path.mkdir(parents=True, exist_ok=True)

    return directories
