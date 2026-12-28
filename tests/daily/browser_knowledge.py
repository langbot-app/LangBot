"""Installed Knowledge and model dependencies for real browser interactions."""

from contextlib import contextmanager
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document

from tests.daily.browser_support import add_chat_model, add_provider, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.test_knowledge_customer_journey import _install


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
        'LANGBOT_KNOWLEDGE_ARCHIVE': str(archive),
        'LANGBOT_KNOWLEDGE_WORD': str(word),
        'LANGBOT_KNOWLEDGE_PROVIDER': provider,
        'LANGBOT_KNOWLEDGE_MODEL': model,
        'LANGBOT_KNOWLEDGE_EMBEDDING': embedding,
        'LANGBOT_KNOWLEDGE_RUNNER': runner,
    }
    records = backend.records()
    assert any(r['path'] == '/v1/embeddings' and r['status'] == 200 for r in records)
    assert [(r['request']['model'], r['status']) for r in records if r['path'] == '/v1/chat/completions'] == [
        ('browser-model', 200),
        ('browser-support', 200),
    ]
