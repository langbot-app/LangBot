"""Exercise both decisions on separate, disposable OSS knowledge backups."""

from contextlib import closing, contextmanager
import json
import sqlite3
from uuid import uuid4

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.test_knowledge_customer_journey import _install

ENGINE = 'langbot-team/LangRAG'
FLAG = 'rag_plugin_migration_needed'


@contextmanager
def _backup(client, token, tmp_path, *, restore):
    _install(client, token, tmp_path, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', ENGINE)
    workspace = api(client.get('/api/v1/workspaces/current'))['workspace']['uuid']
    neighbor = api(
        client.post(
            '/api/v1/knowledge/bases',
            json={
                'name': 'Current shelf',
                'knowledge_engine_plugin_id': ENGINE,
            },
        )
    )['uuid']
    path = (tmp_path / 'core/data/langbot.db').resolve(strict=True)
    assert path.is_relative_to(tmp_path.resolve())
    older = [
        (str(uuid4()), 'Dock records', 'Service desk', str(uuid4()), 3),
        (str(uuid4()), 'Route notes 北区', 'Dispatch', str(uuid4()), 9),
    ]
    # Old installations kept the backup outside the current workspace tables.
    # Never repurpose an existing backup or write to a configured external DB.
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db:
        with db:
            db.execute('PRAGMA foreign_keys = ON')
            assert db.execute('SELECT uuid FROM knowledge_bases WHERE workspace_uuid=?', (workspace,)).fetchall() == [
                (neighbor,)
            ]
            db.execute(
                'CREATE TABLE knowledge_bases_backup (uuid TEXT PRIMARY KEY, name TEXT, description TEXT, '
                'emoji TEXT, embedding_model_uuid TEXT, top_k INTEGER, created_at DATETIME, updated_at DATETIME)'
            )
            db.executemany(
                "INSERT INTO knowledge_bases_backup VALUES (?, ?, ?, '📚', ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                older,
            )
            db.execute(
                "INSERT INTO workspace_metadata (workspace_uuid, key, value) VALUES (?, ?, 'true') "
                "ON CONFLICT(workspace_uuid, key) DO UPDATE SET value='true'",
                (workspace, FLAG),
            )
        yield {
            'LANGBOT_CURRENT_SHELF': neighbor,
            'LANGBOT_BACKUP_IDS': json.dumps([row[0] for row in older]),
        }

        assert db.execute(
            'SELECT value FROM workspace_metadata WHERE workspace_uuid=? AND key=?', (workspace, FLAG)
        ).fetchone() == ('false',)
        assert (
            db.execute(
                'SELECT uuid, name, description, embedding_model_uuid, top_k FROM knowledge_bases_backup ORDER BY name'
            ).fetchall()
            == older
        )
        rows = db.execute(
            'SELECT uuid, name, description, collection_id, creation_settings, retrieval_settings '
            'FROM knowledge_bases WHERE workspace_uuid=? AND uuid<>? ORDER BY name',
            (workspace, neighbor),
        ).fetchall()
        expected = older if restore else []
        assert len(rows) == len(expected)
        for row, (uuid, name, description, model, top_k) in zip(rows, expected):
            assert row[:4] == (uuid, name, description, uuid)
            assert json.loads(row[4]) == {'embedding_model_uuid': model}
            assert json.loads(row[5]) == {'top_k': top_k}


def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    return _backup(client, token, tmp_path, restore=True)


def prepare_dismissal(client, token, pipeline_id, tmp_path, mock_llm):
    return _backup(client, token, tmp_path, restore=False)
