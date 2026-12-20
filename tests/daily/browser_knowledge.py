"""Installed Knowledge and model dependencies for real browser interactions."""

from contextlib import contextmanager

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.test_knowledge_customer_journey import _install
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID, package_local_agent_plugin
from tests.e2e.utils.runner_runtime import install_plugin, wait_for_runner


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    install_plugin(client, token, package_local_agent_plugin(tmp_path), LOCAL_RUNNER_ID)
    assert LOCAL_RUNNER_ID in wait_for_runner(client, token, runner_id=LOCAL_RUNNER_ID)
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

    def post(path, **body):
        return api(client.post('/api/v1/provider/' + path, json=body))['uuid']

    provider = post(
        'providers',
        name='Browser support desk',
        requester='openai-chat-completions',
        base_url=backend.base_url,
        api_keys=['fixture'],
    )
    embedding = post('models/embedding', name='mock-embedding', provider_uuid=provider)
    model = post('models/llm', name='browser-support', provider_uuid=provider, abilities=[])
    yield {
        'LANGBOT_KNOWLEDGE_PROVIDER': provider,
        'LANGBOT_KNOWLEDGE_MODEL': model,
        'LANGBOT_KNOWLEDGE_EMBEDDING': embedding,
        'LANGBOT_KNOWLEDGE_RUNNER': LOCAL_RUNNER_ID,
    }
    records = backend.records()
    assert any(r['path'] == '/v1/embeddings' and r['status'] == 200 for r in records)
    assert [(r['request']['model'], r['status']) for r in records if r['path'] == '/v1/chat/completions'] == [
        ('browser-model', 200),
        ('browser-support', 200),
    ]
