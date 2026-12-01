"""Exercise the operator CLI against a fresh PostgreSQL database on the state server."""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import yaml

from tools.regression.regression_api_checks import check
from tools.regression.run_ledger import parse_postgresql_reference


ROOT = Path(__file__).resolve().parents[2]
OPERATOR_ENV = 'LANGBOT_CLOUD_MIGRATION_DSN'


def _aliased_operator_dsn(database_url, host):
    """Return the same operator DSN addressed through an equivalent host.

    ``host`` is the configured runtime endpoint host. The alias is the other
    loopback spelling, so the alias is reachable but still a distinct endpoint
    string for the release-migration identity guard.
    """

    reference = urlsplit(database_url)
    alias_host = '127.0.0.1' if host.casefold() == 'localhost' else 'localhost'
    userinfo, separator, _ = reference.netloc.rpartition('@')
    credentials = userinfo + separator
    port = f':{reference.port}' if reference.port is not None else ''
    return reference._replace(netloc=f'{credentials}{alias_host}{port}').geturl()


async def _check_database(options, database, role, invoke, row):
    import asyncpg
    from alembic.script import ScriptDirectory

    head = ScriptDirectory(str(ROOT / 'src/langbot/pkg/persistence/alembic')).get_current_head()
    async with AsyncExitStack() as cleanup:
        admin = await asyncpg.connect(**options, timeout=10, command_timeout=15)
        cleanup.push_async_callback(admin.close)
        # Identifiers are generated locally. Register cleanup only after each CREATE succeeds.
        await admin.execute(f'CREATE ROLE {role} LOGIN')
        cleanup.push_async_callback(admin.execute, f'DROP ROLE {role}')
        await admin.execute(f'CREATE DATABASE {database} TEMPLATE template0')
        cleanup.push_async_callback(admin.execute, f'DROP DATABASE {database} WITH (FORCE)')
        connection = await asyncpg.connect(**{**options, 'database': database}, timeout=10, command_timeout=15)
        cleanup.push_async_callback(connection.close)
        for name in ('migration', 'repeat_migration'):
            process = invoke()
            check(row, name + '_exit', process.returncode == 0, f'{name} CLI exited with code {process.returncode}')
            revisions = await connection.fetch('SELECT version_num FROM public.alembic_version')
            check(row, name + '_head', [record[0] for record in revisions] == [head], 'Unexpected Alembic revision')
            schema = await connection.fetchval(
                """SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'vector')
                   AND to_regclass('public.langbot_vectors') IS NOT NULL
                   AND to_regclass('public.ix_langbot_vectors_hnsw_cosine_384') IS NOT NULL"""
            )
            check(row, name + '_pgvector', schema, 'Expected pgvector extension, table and dimension index')


def check_release_migration(database_url, env, python_command, row, timeout):
    options = parse_postgresql_reference(database_url)
    suffix = secrets.token_hex(10)
    database, role = 'lb_release_' + suffix, 'lb_release_runtime_' + suffix
    dsn = urlsplit(database_url)._replace(path='/' + database).geturl()
    template = yaml.safe_load((ROOT / 'src/langbot/templates/config.yaml').read_text())
    template['database'].update(
        use='postgresql',
        postgresql={'host': options['host'], 'port': options['port'], 'database': database, 'user': role},
    )
    template['vdb'].update(use='pgvector', pgvector={'allowed_dimensions': [384], 'use_business_database': True})
    config = yaml.safe_dump(template)
    child_env = {k: v for k, v in env.items() if not k.upper().startswith(('DATABASE__', 'VDB__'))}
    with TemporaryDirectory(dir=Path(env['LANGBOT_DATA_ROOT']).parent) as directory:
        data = Path(directory) / 'data'
        data.mkdir()

        def invoke(operator_dsn=dsn, **overrides):
            # LoadConfigStage persists env overrides, so start each case with the same config.
            (data / 'config.yaml').write_text(config)
            return subprocess.run(
                [*python_command, '-m', 'langbot', 'migrate', '--cloud'],
                env={**child_env, 'LANGBOT_DATA_ROOT': str(data), OPERATOR_ENV: operator_dsn, **overrides},
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=timeout(60),
            )

        # No target database exists yet. A connection error cannot satisfy the guard oracle.
        marker = secrets.token_hex(16)
        malformed = 'invalid-dsn-' + marker
        # The same database on an aliased host is still a different configured
        # endpoint: accepting it would migrate an endpoint the runtime is not
        # pointed at. The vdb backend must also stay on the business database,
        # otherwise vectors land outside the release-created schema.
        aliased = _aliased_operator_dsn(dsn, options['host'])
        for name, operator_dsn, overrides, diagnostic in (
            ('sqlite', dsn, {'DATABASE__USE': 'sqlite'}, 'SQLite fallback is forbidden'),
            ('blank_dsn', ' ', {}, 'requires the operator DSN in environment variable'),
            ('vdb_use', dsn, {'VDB__USE': 'chroma'}, 'requires vdb.use=pgvector'),
            ('dimensions', dsn, {'VDB__PGVECTOR__ALLOWED_DIMENSIONS': '1'}, 'outside the release-created index set'),
            ('separate_database', dsn, {'VDB__PGVECTOR__USE_BUSINESS_DATABASE': 'false'}, 'use_business_database=true'),
            (
                'endpoint_alias',
                aliased,
                {},
                'must target the configured runtime PostgreSQL endpoint',
            ),
            ('malformed_dsn', malformed, {}, 'operator DSN is invalid'),
        ):
            process = invoke(operator_dsn, **overrides)
            output = process.stdout + process.stderr
            check(
                row, name + '_rejected', process.returncode > 0 and diagnostic in output, f'Expected {name} rejection'
            )
            if name == 'malformed_dsn':
                check(row, 'dsn_redacted', marker not in output, 'Malformed operator DSN appeared in CLI output')

        asyncio.run(_check_database(options, database, role, invoke, row))
