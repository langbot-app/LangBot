"""PostgreSQL configuration and read-only regression ledger coverage."""

from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tests.e2e.utils.config_factory import create_minimal_config, parse_postgresql_url
from tools.entrypoints.regression_ci import ledger_reference, validate_database_options
from tools.entrypoints.regression_suite import Suite
from tools.regression.regression_mixed import interval
from tools.regression.run_ledger import DatabaseRow, connect_readonly, suite_ledger_reference


class PostgreSQLConfigTests(unittest.TestCase):
    def test_dsn_is_parsed_into_core_fields(self):
        config = parse_postgresql_url('postgresql+asyncpg://qa%40user:p%40ss@db.example:5433/langbot?sslmode=require')
        self.assertEqual(
            config,
            {
                'url': 'postgresql+asyncpg://qa%40user:p%40ss@db.example:5433/langbot?sslmode=require',
                'host': 'db.example',
                'port': 5433,
                'user': 'qa@user',
                'password': 'p@ss',
                'database': 'langbot',
            },
        )

    def test_non_postgres_and_incomplete_dsns_fail_closed(self):
        values = (
            'mysql://user:pass@host/db',
            'postgresql://host',
            'postgresql://user@/db',
            'postgresql://user@host/',
            'postgresql://user:pass@host:0/db',
            'postgresql://user:pass@host/db/extra',
            'postgresql://user:pass@host/db name',
            'postgresql://user:pass@host/db?ssl=require&sslmode=disable',
        )
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_postgresql_url(value)

    def test_sqlite_config_remains_the_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = create_minimal_config(Path(directory))
            config = yaml.safe_load(path.read_text())
        self.assertEqual(config['database']['use'], 'sqlite')
        self.assertNotIn('url', config['database']['postgresql'])

    def test_postgres_config_selects_the_postgres_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            path = create_minimal_config(Path(directory), database_url='postgresql://qa:secret@db:5432/langbot')
            config = yaml.safe_load(path.read_text())
        self.assertEqual(config['database']['use'], 'postgresql')
        self.assertEqual(config['database']['postgresql']['host'], 'db')
        self.assertEqual(config['database']['postgresql']['database'], 'langbot')

    def test_environment_database_url_is_supported(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict('os.environ', {'LANGBOT_REGRESSION_DATABASE_URL': 'postgresql://qa:secret@db/langbot'}),
        ):
            path = create_minimal_config(Path(directory))
            config = yaml.safe_load(path.read_text())
        self.assertEqual(config['database']['use'], 'postgresql')

    def test_postgres_rejects_sqlite_write_options(self):
        with self.assertRaisesRegex(ValueError, 'cannot be used with PostgreSQL'):
            validate_database_options('postgresql://qa:secret@db/langbot', sqlite_queue='on')
        with self.assertRaisesRegex(ValueError, 'cannot be used with PostgreSQL'):
            validate_database_options('postgresql://qa:secret@db/langbot', sqlite_timing='1')

    def test_endurance_uses_explicit_database_url_for_in_process_checks(self):
        database_url = 'postgresql://qa:secret@db/langbot'
        self.assertEqual(ledger_reference(database_url, Path('empty.db')), database_url)
        self.assertEqual(ledger_reference(None, Path('sqlite.db')), Path('sqlite.db'))

    def test_suite_artifacts_redact_database_url_and_password(self):
        database_url = 'postgresql://qa:p%40ss@db:5432/langbot'
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'suite'
            output.mkdir()
            suite = Suite(
                {'cli': {'config': 'config.yaml'}, 'cases': [], 'vars': {}},
                Path(directory) / 'profile.json',
                output,
                {'LANGBOT_REGRESSION_DATABASE_URL': database_url},
            )
            for name in ('profile.json', 'cases.json', 'summary.json'):
                suite.write(name, {'core_db_url': database_url, 'password': 'p@ss'})
                content = (output / name).read_text()
                self.assertNotIn(database_url, content)
                self.assertNotIn('p@ss', content)
                self.assertIn('[REDACTED]', content)

    def test_private_request_keeps_credentials_and_public_artifacts_redact_them(self):
        database_url = 'postgresql://qa:p%40ss@db:5432/langbot'
        api_key = 'qa-api-key'
        group_secret = 'qa-group-secret'
        profile = {'cli': {'config': 'config.yaml'}, 'cases': [], 'vars': {'core_db_url': database_url}}
        env = {
            'LANGBOT_REGRESSION_DATABASE_URL': database_url,
            'LANGBOT_QA_API_KEY': api_key,
            'LANGBOT_QA_GROUP_SECRET': group_secret,
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'suite'
            output.mkdir()
            suite = Suite(profile, Path(directory) / 'profile.json', output, env)
            value = {'api_key': api_key, 'group_secret': group_secret, 'core_db_url': database_url}

            request_path = Path(suite.write('request.json', value))
            request = request_path.read_text()
            self.assertEqual(request_path, output.resolve() / '.private/request.json')
            self.assertIn(api_key, request)
            self.assertIn(group_secret, request)
            self.assertIn(database_url, request)
            self.assertEqual(suite_ledger_reference(suite), database_url)

            for name in ('cases.json', 'profile.json'):
                suite.write(name, value)
                content = (output / name).read_text()
                self.assertNotIn(api_key, content)
                self.assertNotIn(group_secret, content)
                self.assertNotIn(database_url, content)
                self.assertNotIn('p@ss', content)
                self.assertIn('[REDACTED]', content)

    def test_database_rows_normalize_timestamps_and_raise_key_error(self):
        row = DatabaseRow(
            {
                'started_at': datetime(2026, 11, 29, 1, 2, 3),
                'created_on': date(2026, 11, 29),
            }
        )
        self.assertEqual(row['started_at'], '2026-11-29T01:02:03')
        self.assertEqual(row['created_on'], '2026-11-29')
        with self.assertRaises(KeyError):
            row['missing']

    def test_postgres_ledger_queries_use_backend_neutral_rows(self):
        calls = []
        started_at = datetime(2026, 11, 29, 1, 2, 3, tzinfo=timezone.utc)
        finished_at = datetime(2026, 11, 29, 1, 2, 4, tzinfo=timezone.utc)

        class FakeConnection:
            async def fetch(self, query, *params):
                self.query = query
                self.params = params
                return [
                    {
                        'run_id': 'run-1',
                        'status': 'completed',
                        'conversation_id': 'group-1',
                        'started_at': started_at,
                        'finished_at': finished_at,
                        'created_at': date(2026, 11, 29),
                    },
                ]

            async def close(self):
                return None

        async def fake_connect(**kwargs):
            calls.append(kwargs)
            return FakeConnection()

        fake_asyncpg = SimpleNamespace(connect=fake_connect)
        with patch.dict(sys.modules, {'asyncpg': fake_asyncpg}):
            with connect_readonly('postgresql://qa:secret@db/langbot?sslmode=require') as connection:
                connection.row_factory = sqlite3.Row
                rows = connection.execute(
                    'SELECT run_id, status, conversation_id FROM agent_run WHERE id>?', (7,)
                ).fetchall()
                self.assertEqual(rows[0]['status'], 'completed')
                self.assertEqual(rows[0][:2], ('run-1', 'completed'))
                self.assertEqual(dict(rows[0])['run_id'], 'run-1')
                self.assertEqual(
                    interval(rows[0]['started_at'], rows[0]['finished_at']),
                    (started_at.timestamp(), finished_at.timestamp()),
                )
                self.assertNotIn('datetime', json.dumps(dict(rows[0])))
            self.assertEqual(calls[0]['ssl'], 'require')
            self.assertEqual(calls[0]['host'], 'db')
            self.assertEqual(calls[0]['port'], 5432)
            self.assertEqual(calls[0]['user'], 'qa')
            self.assertEqual(calls[0]['password'], 'secret')
            self.assertEqual(calls[0]['database'], 'langbot')
            self.assertNotIn('dsn', calls[0])

    def test_postgresql_query_conversion_handles_braces_and_parameter_mismatch(self):
        from tools.regression.run_ledger import PostgreSQLReadonlyConnection

        self.assertEqual(
            PostgreSQLReadonlyConnection._query("SELECT '{value}' WHERE id=?", (7,)),
            "SELECT '{value}' WHERE id=$1",
        )
        with self.assertRaises(ValueError):
            PostgreSQLReadonlyConnection._query('SELECT * FROM agent_run WHERE id=?', ())

    def test_explicit_postgresql_url_precedes_environment_and_invalid_environment_fails_closed(self):
        class FakeConnection:
            async def close(self):
                return None

        async def fake_connect(**_kwargs):
            return FakeConnection()

        with patch.dict(sys.modules, {'asyncpg': SimpleNamespace(connect=fake_connect)}):
            with patch.dict('os.environ', {'LANGBOT_REGRESSION_DATABASE_URL': 'mysql://qa:secret@db/langbot'}):
                with connect_readonly('postgresql://qa:secret@db/langbot') as connection:
                    self.assertIsNotNone(connection)
        with patch.dict('os.environ', {'LANGBOT_REGRESSION_DATABASE_URL': 'mysql://qa:secret@db/langbot'}):
            with self.assertRaisesRegex(ValueError, 'must use postgresql'):
                connect_readonly(Path('missing.db'))

    def test_profile_validation_accepts_sqlite_or_postgresql_database_backend_only(self):
        from tools.entrypoints.regression_ci import suite_profile
        from tools.entrypoints.regression_suite import validate

        for backend in ('sqlite', 'postgresql'):
            with self.subTest(backend=backend):
                profile, _ = suite_profile('state', 'backend-test')
                profile['database_backend'] = backend
                validate(profile)

        profile, _ = suite_profile('state', 'backend-test')
        profile['database_backend'] = 'mysql'
        with self.assertRaisesRegex(ValueError, 'database_backend must be sqlite or postgresql'):
            validate(profile)


if __name__ == '__main__':
    unittest.main()
