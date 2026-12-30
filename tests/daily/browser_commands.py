"""Check Telegram command selection, one successful sync and restart deduplication."""

from contextlib import contextmanager
import json
import time

from tests.e2e.test_external_runners_protocol_e2e import api


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    root = '/api/v1/platform/bots'
    bot = api(
        client.post(
            root,
            json={
                'name': 'Parcel command menu',
                'adapter': 'telegram-omni',
                'adapter_config': {'token': '42:fixture', 'markdown_card': False, 'enable-stream-reply': False},
                'enable': True,
                'command_settings': {
                    'enabled': True,
                    'prefixes': ['/'],
                    'processors': [],
                    'platform_commands': {'enabled': True, 'selected': ['whoami']},
                },
                'event_bindings': [
                    {
                        'id': 'orders',
                        'event_pattern': 'message.received',
                        'target_type': 'pipeline',
                        'target_uuid': pipeline_id,
                    }
                ],
            },
        )
    )['uuid']
    events = tmp_path / 'core/command-requests.jsonl'
    deadline = time.monotonic() + 30
    while True:
        record = api(client.get(root + '/' + bot))['bot']
        if (record.get('platform_command_sync') or {}).get('error'):
            break
        assert time.monotonic() < deadline, 'Initial Telegram registration did not finish'
        time.sleep(0.2)
    assert events.is_file(), 'Registration did not reach the in-memory Bot API'
    yield {'LANGBOT_COMMANDS_BOT': bot}
    saved = api(client.get(root + '/' + bot))['bot']
    sync = saved['platform_command_sync']
    assert sync['synced_at'] and not sync['error']
    assert saved['command_settings']['platform_commands'] == {'enabled': True, 'selected': ['whoami']}
    rejected, *accepted = map(json.loads, events.read_text().splitlines())
    assert not rejected['accepted'] and rejected['commands'] == ['whoami']
    assert accepted and all(
        row['accepted'] and row['commands'] == ['whoami'] and row['has_descriptions'] for row in accepted
    )
    assert [row['locale'] for row in accepted] == sync['locales']
