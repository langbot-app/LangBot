"""PostgreSQL configuration and read-only regression ledger coverage."""

from pathlib import Path
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tests.e2e.utils.config_factory import create_minimal_config, parse_postgresql_url
from tools.entrypoints.regression_ci import validate_database_options
from tools.regression.run_ledger import connect_readonly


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
        values = ('mysql://user:pass@host/db', 'postgresql://host', 'postgresql://user@/db', 'postgresql://user@host/')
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

    def test_postgres_ledger_queries_use_backend_neutral_rows(self):
        class FakeConnection:
            async def fetch(self, query, *params):
                self.query = query
                self.params = params
                return [
                    {'run_id': 'run-1', 'status': 'completed', 'conversation_id': 'group-1'},
                ]

            async def close(self):
                return None

        async def fake_connect(**_kwargs):
            return FakeConnection()

        fake_asyncpg = SimpleNamespace(connect=fake_connect)
        with patch.dict(sys.modules, {'asyncpg': fake_asyncpg}):
            with connect_readonly('postgresql://qa:secret@db/langbot') as connection:
                connection.row_factory = object()
                rows = connection.execute(
                    'SELECT run_id, status, conversation_id FROM agent_run WHERE id>?', (7,)
                ).fetchall()
                self.assertEqual(rows[0]['status'], 'completed')
                self.assertEqual(rows[0][:2], ('run-1', 'completed'))
                self.assertEqual(dict(rows[0])['run_id'], 'run-1')


if __name__ == '__main__':
    unittest.main()
