"""Independent issuer and persisted provider checks on this disposable Core."""

from contextlib import contextmanager

from tests.e2e.test_external_runners_protocol_e2e import api


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    yield {}
    events = (tmp_path / 'core/device-events.txt').read_text().splitlines()
    # Slow machines may perform another pending poll before cancellation. Each
    # generation must have exactly one successful exchange, on its second request.
    assert [event for event in events if event != 'pending'] == ['start', 'start', 'approved', 'issued'] * 2
    assert events.count('pending') >= 2
    root = '/api/v1/provider/providers'
    providers = api(client.get(root))['providers']
    (record,) = [row for row in providers if row['name'] == 'Parcel subscription']
    assert record['requester'] == 'openai-codex'
    assert api(client.get(f'{root}/{record["uuid"]}/codex/status')) == {
        'connected': False,
        'status': 'disconnected',
        'expires_at': None,
    }
