"""Installed Knowledge and model dependencies for real browser interactions."""

from contextlib import closing, contextmanager
import sqlite3
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document

from tests.daily.browser_support import add_chat_model, add_provider, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.test_knowledge_customer_journey import _install


def _legacy_library(client, tmp_path):
    """Recreate pre-plugin passages without retaining an original or a document revision."""
    # Modern uploads publish document versions. Start with a fresh, uninitialized
    # library so the runtime sees the historical rows on its first read.
    kb = api(
        client.post(
            '/api/v1/knowledge/bases',
            json={
                'name': 'Historical dispatch records',
                'knowledge_engine_plugin_id': 'langbot-team/LangRAG',
                'defer_initialization': True,
            },
        )
    )['uuid']
    database = (tmp_path / 'core/data/langbot.db').resolve(strict=True)
    assert database.is_relative_to(tmp_path.resolve())
    with closing(sqlite3.connect(f'{database.as_uri()}?mode=rw', uri=True)) as db, db:
        db.execute('PRAGMA foreign_keys = ON')
        (workspace,) = db.execute(
            "UPDATE knowledge_bases SET initialized=1 WHERE uuid=? AND initialized=0 AND retrieval_mode='legacy' "
            'RETURNING workspace_uuid',
            (kb,),
        ).fetchone()
        for name, label, count in [('Ledger.md', 'Quay', 21), ('Notice.md', 'Berth', 1)]:
            file_id = str(uuid4())
            db.execute(
                'INSERT INTO knowledge_base_files '
                '(uuid, workspace_uuid, kb_id, file_name, extension, created_at, status, artifact_id, document_version) '
                "VALUES (?, ?, ?, ?, 'md', CURRENT_TIMESTAMP, 'completed', NULL, 0)",
                (file_id, workspace, kb, name),
            )
            # The legacy reader orders by chunk UUID. Insert in reverse to
            # distinguish stable pagination from accidental insertion order.
            db.executemany(
                'INSERT INTO knowledge_base_chunks (uuid, workspace_uuid, file_id, text) VALUES (?, ?, ?, ?)',
                [
                    (f'{file_id}-{number:02d}', workspace, file_id, f'{label} {number}')
                    for number in range(count, 0, -1)
                ],
            )
    return kb


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    runner = install_local_agent(client, token, tmp_path)
    _install(
        client, token, tmp_path, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', 'langbot-team/LangRAG'
    )

    # A chat may return the scripted answer only if the current turn includes
    # the revised evidence and contains neither the stale nor the unrelated text.
    backend = mock_llm(
        {
            'browser-support': {
                'steps': [
                    {
                        'expect_current_retrieved': 'DEPOT806',
                        'forbid_prompt': ['DEPOT214', 'DEPOT729'],
                        'content': 'Return the Frostglass headset to depot 806.',
                    }
                ],
            },
            'browser-model': {'steps': [{'content': 'Model is ready.'}]},
        }
    )

    provider = add_provider(client, backend, 'Browser support desk')
    embedding = api(
        client.post('/api/v1/provider/models/embedding', json={'name': 'mock-embedding', 'provider_uuid': provider})
    )['uuid']
    model = add_chat_model(client, provider, 'browser-support')
    # Keep model administration independent of the retrieval provider. Only
    # the name saved by the editor should reach this second HTTP endpoint.
    managed = mock_llm({'browser-revised': {'steps': [{'content': 'Edited model is ready.'}]}})

    archive = tmp_path / 'Dispatch.zip'
    with ZipFile(archive, 'w', compression=ZIP_DEFLATED) as bundle:
        bundle.writestr('orders/Returns.md', 'Nimbus returns go to BAY328.')
        bundle.writestr('Pickup.md', 'Parcel pickup uses LOCKER942.')
        bundle.writestr('.drafts/Obsolete.md', 'RETIRED716')
    word = tmp_path / 'Counter.docx'
    document = Document()
    document.add_paragraph('COUNTER372')
    document.save(word)

    yield {
        'LANGBOT_LEGACY_LIBRARY': _legacy_library(client, tmp_path),
        'LANGBOT_MANAGED_PROVIDER_URL': managed.base_url,
        'LANGBOT_KNOWLEDGE_ARCHIVE': str(archive),
        'LANGBOT_KNOWLEDGE_WORD': str(word),
        'LANGBOT_KNOWLEDGE_PROVIDER': provider,
        'LANGBOT_KNOWLEDGE_MODEL': model,
        'LANGBOT_KNOWLEDGE_EMBEDDING': embedding,
        'LANGBOT_KNOWLEDGE_RUNNER': runner,
    }
    records = backend.records()
    # Building the index must embed each published passage once, never its
    # superseded revision. Queries use different text from these markers.
    inputs = []
    for record in records:
        if record['path'] == '/v1/embeddings':
            assert record['status'] == 200 and record['response_complete']
            values = record['request']['input']
            inputs.extend([values] if isinstance(values, str) else values)
    for marker in ('HATCH082', 'ARCH519'):
        assert sum(marker in text for text in inputs) == 1, marker
    assert all('HATCH061' not in text for text in inputs)
    assert [(r['request']['model'], r['status']) for r in records if r['path'] == '/v1/chat/completions'] == [
        ('browser-model', 200),
        ('browser-support', 200),
    ]
    (probe,) = managed.records(expected=1)
    assert probe['path'] == '/v1/chat/completions' and probe['request']['model'] == 'browser-revised'
    assert probe['status'] == 200 and probe['response_complete']
