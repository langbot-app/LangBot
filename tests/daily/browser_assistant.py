"""Two local model choices for the installed Workspace assistant."""

from contextlib import contextmanager

from tests.daily.browser_support import add_provider
from tests.e2e.test_external_runners_protocol_e2e import api


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    backend = mock_llm(
        {
            'desk-main': {'steps': [{'content': 'Ready'}]},
            'desk-alternate': {'steps': [{'content': 'Alternate'}]},
        }
    )
    provider = add_provider(client, backend, 'Local desk')
    ids = {}
    for name in ('desk-main', 'desk-alternate'):
        ids[name] = api(
            client.post(
                '/api/v1/provider/models/llm',
                json={
                    'name': name,
                    'provider_uuid': provider,
                    'abilities': ['func_call'],
                    'extra_args': {'request_policy': {'retries': 0}},
                },
            )
        )['uuid']
    yield {'LANGBOT_DESK_MAIN': ids['desk-main'], 'LANGBOT_DESK_ALT': ids['desk-alternate']}
    # group_ack independently checks actual prior user and assistant turns.
    expected = {
        'ac01': 'desk-main',
        'ac02': 'desk-main',
        'ac03': 'desk-main',
        'ad01': 'desk-alternate',
        'ad02': 'desk-alternate',
        'ae01': 'desk-main',
        'af01': 'desk-main',
        'ba01': 'desk-main',
    }
    calls = backend.records(expected=len(expected))
    assert all(r['status'] == 200 and r['response_complete'] for r in calls)
    assert [(r['response']['content'].split('GROUP_ACK=')[-1], r['request']['model']) for r in calls] == list(
        expected.items()
    )
