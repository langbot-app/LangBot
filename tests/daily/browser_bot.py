"""Check the prompts following a bot reset and capture one signed push to a private peer."""

from contextlib import contextmanager

from tests.daily.browser_support import add_chat_model, add_provider, create_chat_pipeline, install_local_agent
from tools.cases.lifecycle import CallbackReceiver


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    runner = install_local_agent(client, token, tmp_path)
    backend = mock_llm({'bot-history': {'steps': [{'content': 'Received'}]}})
    provider = add_provider(client, backend, 'Session history')
    model = add_chat_model(client, provider, 'bot-history')
    with CallbackReceiver('daily-test-only') as receiver:
        yield {
            'LANGBOT_BOT_HISTORY': create_chat_pipeline(client, runner, model, 'Conversation reset'),
            'LANGBOT_PUSH_RECEIVER': receiver.url,
        }
        with receiver.condition:
            assert receiver.condition.wait_for(lambda: len(receiver.records) >= 2, timeout=10)
    # The peer rejects the first callback, then records a successful retry.
    rejected, accepted = receiver.records
    assert [rejected['status'], accepted['status']] == [503, 200]
    assert rejected['body'] == accepted['body']
    event = accepted['payload']
    assert event['session_id'] == '521' and event['is_final'] is True
    assert event['message'] == [{'type': 'Plain', 'text': 'LangBot push test'}]

    turns = backend.records(expected=5)
    assert all(r['status'] == 200 and r['response_complete'] for r in turns)
    assert [r['response']['content'] for r in turns] == [
        f'Received GROUP_ACK={marker}' for marker in ('da01', 'db01', 'da02', 'da03', 'db02')
    ]
