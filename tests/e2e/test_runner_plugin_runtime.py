"""E2E tests for pluginized Runner execution.

This module starts the real LangBot backend with the plugin system enabled and
loads a deterministic Runner plugin through the real SDK Plugin Runtime.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.process_manager import find_project_root
from tests.e2e.utils.runner_runtime import (
    QA_RUNNER_ID,
    create_boundary_pipeline,
    free_port,
    init_and_auth,
    install_plugin,
    wait_for_runner,
)

pytestmark = pytest.mark.e2e


def test_plugin_runtime_discovers_runner(
    qa_runner,
    runner_langbot_process,
    runner_e2e_tmpdir,
):
    """Pipeline metadata should include the real runtime-discovered QA runner."""
    runner_client, token = qa_runner
    option_names = wait_for_runner(runner_client, token)
    if QA_RUNNER_ID in option_names:
        return

    host_stdout, host_stderr = runner_langbot_process.get_logs()
    runtime_stdout = (runner_e2e_tmpdir / 'plugin-runtime.stdout.log').read_text(encoding='utf-8', errors='replace')
    runtime_stderr = (runner_e2e_tmpdir / 'plugin-runtime.stderr.log').read_text(encoding='utf-8', errors='replace')
    assert QA_RUNNER_ID in option_names, (
        f'{QA_RUNNER_ID} was not discovered\n'
        f'Host stdout (tail):\n{host_stdout[-20_000:]}\nHost stderr (tail):\n{host_stderr[-20_000:]}\n'
        f'Runtime stdout (tail):\n{runtime_stdout[-20_000:]}\n'
        f'Runtime stderr (tail):\n{runtime_stderr[-20_000:]}'
    )


def test_host_orchestrator_runs_runner_and_records_ledger(qa_runner, runner_e2e_tmpdir):
    """Create/configure/debug an Agent through HTTP and persist Runner side effects."""
    runner_client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    create_response = runner_client.post(
        '/api/v1/agents',
        headers=headers,
        json={
            'kind': 'agent',
            'name': 'Runner E2E Agent',
            'description': 'Exercises the installed QA Runner.',
            'emoji': 'QA',
            'supported_event_patterns': ['message.*'],
            'config': {
                'runner': {'id': QA_RUNNER_ID},
                'runner_config': {QA_RUNNER_ID: {}},
                'allowed_platform_tools': ['event_reply', 'platform_get_user_info'],
            },
        },
    )
    assert create_response.status_code == 200, create_response.text
    create_payload = create_response.json()
    assert create_payload['code'] == 0, create_payload
    agent_uuid = create_payload['data']['uuid']

    get_response = runner_client.get(f'/api/v1/agents/{agent_uuid}', headers=headers)
    assert get_response.status_code == 200, get_response.text
    stored_agent = get_response.json()['data']['agent']
    assert stored_agent['config']['allowed_platform_tools'] == [
        'event_reply',
        'platform_get_user_info',
    ]

    debug_response = runner_client.post(
        f'/api/v1/agents/{agent_uuid}/debug',
        headers=headers,
        json={
            'event_type': 'message.received',
            'text': 'hello from orchestrator e2e',
            'conversation_id': 'e2e-conversation',
        },
    )
    assert debug_response.status_code == 200, debug_response.text
    debug_payload = debug_response.json()
    assert debug_payload['code'] == 0, debug_payload
    result = debug_payload['data']
    assert result['final_text'] == 'e2e echo: hello from orchestrator e2e'
    assert result['outputs'][0]['role'] == 'assistant'

    from tools.base.service_logs import records

    runtime_file = runner_e2e_tmpdir / 'plugin-runtime.stderr.log'
    with runtime_file.open() as stream:
        warning = next(row for row in records(stream, 'runtime') if row.msg == 'Runner trace probe')
    assert warning.module == 'PLUGIN.e2e/agent-runner-qa' and warning.level == 'WARN'
    assert warning.trace.startswith('Y-')
    detail = runner_client.get('/api/v1/plugins/e2e/agent-runner-qa/logs?level=WARNING', headers=headers)
    assert any(
        row['level'] == 'WARNING' and warning.trace in row['text'] and 'Runner trace probe' in row['text']
        for row in detail.json()['data']['logs']
    )
    with (runner_e2e_tmpdir / 'langbot.stdout.log').open() as stream:
        assert any(
            row.trace == warning.trace and f'/agents/{agent_uuid}/debug ' in row.msg for row in records(stream, 'core')
        )

    db_path = runner_e2e_tmpdir / 'data' / 'langbot.db'
    conn = sqlite3.connect(str(db_path))
    try:
        run_row = conn.execute(
            'SELECT status, runner_id FROM agent_run WHERE event_id = ?',
            (result['event_id'],),
        ).fetchone()
        assert run_row == ('completed', QA_RUNNER_ID)

        event_types = {
            row[0]
            for row in conn.execute(
                'SELECT type FROM agent_run_event WHERE run_id = (SELECT run_id FROM agent_run WHERE event_id = ?)',
                (result['event_id'],),
            ).fetchall()
        }
        assert {'state.updated', 'message.completed', 'run.completed'}.issubset(event_types)

        state_row = conn.execute("SELECT value_json FROM runner_state WHERE state_key = 'e2e.echo_count'").fetchone()
        assert state_row is not None
        assert '"count": 1' in state_row[0]
    finally:
        conn.close()


def test_http_bot_plugin_lifecycle(qa_runner):
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}

    def data(response):
        payload = response.json()
        assert payload['code'] == 0, payload
        return payload['data']

    agent = data(
        client.post(
            '/api/v1/agents',
            headers=headers,
            json={
                'kind': 'agent',
                'name': 'Plugin lifecycle QA',
                'supported_event_patterns': ['message.*'],
                'config': {'runner': {'id': QA_RUNNER_ID}, 'runner_config': {QA_RUNNER_ID: {}}},
            },
        )
    )['uuid']
    pipeline = create_boundary_pipeline(client, token)
    enabled = {'plugins': {'enable_all': False, 'plugins': [{'author': 'e2e', 'name': 'agent-runner-qa'}]}}

    def route(target, uuid, text, priority, policy):
        return {
            'event_pattern': 'message.received',
            'target_type': target,
            'target_uuid': uuid,
            'priority': priority,
            'policy': policy,
            'filters': [{'field': 'message_text', 'operator': 'contains', 'value': text}] if text else [],
        }

    bot = data(
        client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'adapter': 'http_bot',
                'name': 'Plugin lifecycle QA',
                'enable': True,
                'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign', 'callback_timeout': 2},
                'event_bindings': [
                    route('discard', '', 'discard-probe', 4, {}),
                    route('pipeline', pipeline, 'disabled', 3, {}),
                    route('agent', agent, 'agent-probe', 2, enabled),
                    route('pipeline', pipeline, '', 1, enabled),
                ],
                'message_policy': {
                    'plugins': {'enable_all': False, 'plugins': []},
                    'trigger': {
                        'group-respond-rules': {'enabled': True, 'at': True, 'prefix': [], 'regexp': [], 'random': 0}
                    },
                },
            },
        )
    )['uuid']

    def send(text, kind='person'):
        reply = send_bot_text(client, bot, text, session_id='lifecycle', session_type=kind)
        return [item['text'] for item in reply['message'] if item.get('type') == 'Plain']

    assert send('/qa_boundary_command query-probe') == ['command:' + bot]
    assert send('group-probe messaging', 'group') == ['group:' + bot]
    assert send('group-probe agent-probe', 'group') == ['group:' + bot]
    assert data(client.get(f'/api/v1/agents/{agent}/runs', headers=headers))['items'] == []
    assert send('no mention', 'group') == []
    assert send('discard-probe disabled') == []
    disabled_command = '/qa_boundary_command query-probe disabled'
    assert send(disabled_command) == ['e2e echo: ' + disabled_command]
    data(client.put(f'/api/v1/platform/bots/{bot}', headers=headers, json={'message_policy': enabled}))
    registrations = data(client.get(f'/api/v1/platform/bots/{bot}/plugin-registrations', headers=headers))['plugins']
    assert 'GroupMessageReceived' in registrations['e2e/agent-runner-qa']['events']
    assert send('discard-probe') == []
    counts = json.loads(send('lifecycle-counts')[0])
    received = counts['received']
    for text in ('group-probe messaging', 'group-probe agent-probe', 'no mention', 'discard-probe', 'lifecycle-counts'):
        assert received.count(text) == 1, received
    assert disabled_command not in received
    assert 'discard-probe disabled' not in received
    assert 'group-probe messaging' not in counts['ran']
    assert 'no mention' not in counts['ran']

    for mode in ('silent', 'notice'):
        data(
            client.put(
                f'/api/v1/platform/bots/{bot}',
                headers=headers,
                json={
                    'command_settings': {
                        'denied_reply': mode,
                        'plugin_permissions': {'e2e/agent-runner-qa/qa_boundary_command': 'admins'},
                    },
                    'message_policy': {**enabled, 'trigger': {'group-respond-rules': {'enabled': False}}},
                },
            )
        )
        for kind in ('person', 'group'):
            for command in ('/status', '/qa_boundary_command query-probe'):
                reply = send(command, kind)
                if mode == 'silent':
                    assert reply == []
                else:
                    assert reply in (['Permission denied'], ['没有执行此操作的权限'])

    for kind, hook in [('person', 'PersonCommandSent'), ('group', 'GroupCommandSent')]:
        assert send('/whoami hook-probe ' + kind, kind) == [hook + ':1']


@pytest.mark.parametrize('kind', ['person', 'group'])
def test_aggregated_messages_reach_plugin_separately(qa_runner, kind):
    client, token = qa_runner
    pipeline = create_boundary_pipeline(client, token)
    response = client.post(
        '/api/v1/platform/bots',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'name': 'Aggregation ' + kind,
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign', 'callback_timeout': 5},
            'message_policy': {
                'plugins': {'enable_all': True},
                'trigger': {
                    'message-aggregation': {'enabled': True, 'delay': 2},
                    'group-respond-rules': {'enabled': False},
                },
            },
            'event_bindings': [
                {'id': 'chat', 'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': pipeline}
            ],
        },
    ).json()
    assert response['code'] == 0, response
    bot = response['data']['uuid']

    def send(text, sync=False, session=kind):
        return send_bot_text(client, bot, text, session_id=session, session_type=kind, sync=sync)

    first, second = [f'{kind}-aggregate-{i}' for i in (1, 2)]
    send(first)
    assert [
        part['text'] for part in send('/qa_boundary_command query-probe', True)['message'] if part['type'] == 'Plain'
    ] == ['command:' + bot]
    send(second)
    deadline = time.monotonic() + 20
    while True:
        reply = send('lifecycle-counts', True, 'counts-' + kind)
        counts = json.loads(next(part['text'] for part in reply['message'] if part['type'] == 'Plain'))
        if any(first in text and second in text for text in counts['ran']):
            break
        assert time.monotonic() < deadline, counts
    for text in (first, second):
        assert counts['received'].count(text) == 1
        assert text not in counts['ran']
    assert not any('qa_boundary_command' in text and first in text for text in counts['ran'])


def test_missing_agent_route_reports_failure(qa_runner, runner_e2e_tmpdir):
    from uuid import uuid4

    client, token = qa_runner
    headers = {'Authorization': 'Bearer ' + token}

    def create(path, payload):
        response = client.post('/api/v1/' + path, headers=headers, json=payload).json()
        assert response['code'] == 0, response
        return response['data']['uuid']

    agent = create(
        'agents',
        {
            'name': 'Missing target',
            'kind': 'agent',
            'supported_event_patterns': ['message.*'],
            'config': {'runner': {'id': QA_RUNNER_ID}, 'runner_config': {QA_RUNNER_ID: {}}},
        },
    )
    bot = create(
        'platform/bots',
        {
            'name': 'Stale route',
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'inbound_secret': 'qa-sign', 'signature_required': True},
            'event_bindings': [{'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': agent}],
            'message_policy': {'trigger': {'group-respond-rules': {'enabled': False}}},
        },
    )
    stale = str(uuid4())
    with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as database:
        with database:
            assert database.execute('UPDATE agents SET uuid=? WHERE uuid=?', (stale, agent)).rowcount == 1
        try:
            for kind in ('person', 'group'):
                send_bot_text(client, bot, 'missing ' + kind, session_id='missing', session_type=kind, sync=False)
                deadline = time.monotonic() + 15
                while True:
                    row = database.execute(
                        "SELECT metadata_json FROM event_log WHERE bot_id=? AND event_type='message.received' AND input_summary=?",
                        (bot, 'missing ' + kind),
                    ).fetchone()
                    metadata = json.loads(row[0]) if row else {}
                    if metadata.get('routes'):
                        break
                    assert time.monotonic() < deadline, metadata
                    time.sleep(0.1)
                assert metadata['status'] == 'failed', metadata
                (route,) = metadata['routes']
                assert (route['target_uuid'], route['failure_code']) == (agent, 'processor_not_found'), route
        finally:
            with database:
                database.execute('UPDATE agents SET uuid=? WHERE uuid=?', (agent, stale))


@pytest.mark.parametrize('resource', ['readme', 'logs'])
def test_missing_plugin_resource_returns_404(runner_client, resource):
    headers = {'Authorization': f'Bearer {init_and_auth(runner_client)}'}
    response = runner_client.get(f'/api/v1/plugins/e2e/missing-plugin/{resource}', headers=headers)
    assert response.status_code == 404, response.text
    assert response.json()['code'] == 'resource_not_found'


def test_legacy_chat_config_http(runner_client):
    client = runner_client
    headers = {'Authorization': f'Bearer {init_and_auth(client)}'}
    legacy = {'config': {'trigger': {}, 'safety': {}}}

    def request(method, path, **kwargs):
        body = client.request(method, '/api/v1/pipelines' + path, headers=headers, **kwargs).json()
        assert body['code'] == 0, body
        return body['data']

    created = request('POST', '', json={'name': 'Legacy settings', **legacy})
    path = '/' + created['uuid']
    updated = request('PUT', path, json=legacy)
    copied = request('POST', path + '/copy', json=legacy)
    for result in [created, updated, copied]:
        assert result['ignored_keys'] == ['safety', 'trigger']
    for ident in [created['uuid'], copied['uuid']]:
        assert not legacy['config'].keys() & request('GET', '/' + ident)['pipeline']['config'].keys()


def test_upgrade_assistant_actions(qa_runner, runner_e2e_tmpdir):
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    prefix = '/api/v1/platform/bots'
    checks = prefix + '/_/upgrade-checks'

    def request(method, path, **kwargs):
        payload = client.request(method, path, headers=headers, **kwargs).json()
        assert payload['code'] == 0, payload
        return payload['data']

    package_dir = runner_e2e_tmpdir / 'essential-build'
    subprocess.run(
        [sys.executable, '-m', 'langbot_plugin.cli.__init__', 'build', '-o', str(package_dir)],
        cwd=find_project_root() / 'plugins/misc/EssentialCommands',
        check=True,
    )
    (package,) = package_dir.iterdir()
    plugin = 'langbot-team/EssentialCommands'
    install_plugin(client, token, package, runner_id=plugin)
    pipeline = request('POST', '/api/v1/pipelines', json={'name': 'Upgrade assistant'})['uuid']
    bot = request(
        'POST',
        prefix,
        json={
            'name': 'Upgrade assistant',
            'adapter': 'http_bot',
            'enable': False,
            'adapter_config': {},
            'message_policy': {
                'plugins': {'enable_all': False, 'plugins': [{'author': 'langbot-team', 'name': 'EssentialCommands'}]}
            },
            'event_bindings': [
                {
                    'id': 'chat',
                    'event_pattern': 'message.received',
                    'target_type': 'pipeline',
                    'target_uuid': pipeline,
                    'policy': {'output': {'misc': {'at-sender': True}}},
                }
            ],
        },
    )['uuid']
    database = runner_e2e_tmpdir / 'data/langbot.db'
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        (workspace,) = connection.execute('SELECT workspace_uuid FROM bots WHERE uuid=?', (bot,)).fetchone()
        for stage, report in {
            '0059': {'route_overrides': [{'bot_uuid': bot, 'route_id': 'chat', 'chat_uuid': pipeline}]},
            '0060': {'enabled_plugins': {bot: {plugin: [None]}}},
            'commands': {'original_prefixes': ['!']},
        }.items():
            connection.execute(
                'INSERT INTO workspace_metadata (workspace_uuid,key,value) VALUES (?,?,?) '
                'ON CONFLICT(workspace_uuid,key) DO UPDATE SET value=excluded.value',
                (workspace, 'message_policy_upgrade:' + stage, json.dumps(report)),
            )

    def items():
        return {
            item['code']: item for item in request('GET', checks)['items'] if item['params'].get('bot_uuid', bot) == bot
        }

    deadline = time.monotonic() + 30
    while True:
        original = items()
        if 'help' in original.get('plugin_command_collision', {}).get('params', {}).get('names', []):
            break
        if time.monotonic() >= deadline:
            pytest.fail('EssentialCommands did not register help')
        time.sleep(0.25)
    assert set(original) == {
        'command_prefix_changed',
        'command_admin_missing',
        'command_plugin_enabled',
        'plugin_command_collision',
        'equivalent_route_policies',
        'chat_settings_moved',
    }
    assert original['plugin_command_collision']['params']['essential_installed']
    request('POST', checks + '/confirm', json={'id': original['command_admin_missing']['id']})
    assert {code for code, item in items().items() if item['confirmed']} == {'command_admin_missing'}
    request('POST', checks + '/confirm-all')
    assert all(item['confirmed'] for item in items().values())
    with contextlib.closing(sqlite3.connect(database)) as connection:
        (saved,) = connection.execute(
            'SELECT value FROM workspace_metadata WHERE workspace_uuid=? AND key=?',
            (workspace, 'message_policy_upgrade:confirmed'),
        ).fetchone()
        assert {item['id'] for item in original.values()} <= set(json.loads(saved))
    for code, action in [
        ('command_prefix_changed', 'restore_prefixes'),
        ('equivalent_route_policies', 'promote_route_policy'),
        ('command_plugin_enabled', 'remove_plugin'),
        ('plugin_command_collision', 'uninstall_essential'),
    ]:
        result = request('POST', checks + '/action', json={'id': original[code]['id'], 'action': action})
        if action == 'uninstall_essential':
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                task = request('GET', f'/api/v1/system/tasks/{result["task_id"]}')['runtime']
                if task['done']:
                    assert task['exception'] is None
                    break
                time.sleep(0.2)
            else:
                pytest.fail('EssentialCommands uninstall did not complete')
            remaining = items()[code]
            assert remaining['params'] == {'essential_installed': False, 'names': ['whoami']}, remaining
            assert 'uninstall_essential' not in remaining['actions']
        else:
            assert code not in items()
    stored = request('GET', prefix + '/' + bot)['bot']
    assert {'!', '！'} <= set(stored['command_settings']['prefixes'])
    assert stored['message_policy']['plugins']['plugins'] == []
    assert stored['message_policy']['output']['misc']['at-sender'] is True


def _policy_migration_bot(qa_runner, policy):
    """Create a disabled bot with a real pipeline and one legacy route override."""
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    pipeline = create_boundary_pipeline(client, token)
    root = '/api/v1/platform/bots'
    response = client.post(
        root,
        headers=headers,
        json={
            'name': f'Policy migration {pipeline}',
            'adapter': 'http_bot',
            'enable': False,
            'adapter_config': {},
            'event_bindings': [
                {
                    'id': 'legacy',
                    'event_pattern': 'message.received',
                    'target_type': 'pipeline',
                    'target_uuid': pipeline,
                    'policy': policy,
                }
            ],
        },
    )
    assert response.status_code == 200 and response.json()['code'] == 0
    path = root + '/' + response.json()['data']['uuid']

    def request(method='GET', suffix='', **kwargs):
        result = client.request(method, path + suffix, headers=headers, **kwargs)
        assert result.status_code == 200 and result.json()['code'] == 0
        return result.json()['data']

    return request


@pytest.mark.parametrize('disable_rule', [True, False])
def test_group_filter_migration_preview_apply_and_repeat(qa_runner, disable_rule):
    rules = {'enabled': True, 'at': True, 'prefix': ['parcel']}
    request = _policy_migration_bot(qa_runner, {'trigger': {'group-respond-rules': rules}})
    migration = '/group-filter-migration'
    payload = {'disable_pipeline_at_bot': disable_rule}
    before = request()['bot']['event_bindings']
    preview = request('GET', migration)
    assert preview['needs_migration'] is True
    assert [item['binding_id'] for item in preview['bindings_to_update']] == ['legacy']
    assert request()['bot']['event_bindings'] == before

    applied = request('POST', migration, json=payload)
    assert applied['applied'] and applied['updated_bindings'] == ['legacy']
    assert applied['disabled_pipeline_at_bot'] == ([before[0]['target_uuid']] if disable_rule else [])
    saved = request()['bot']['event_bindings']
    assert saved[0]['filters'] == [
        {'field': 'chat_type', 'operator': 'eq', 'value': 'group'},
        {'field': 'is_at_bot', 'operator': 'eq', 'value': True},
    ]
    current = saved[0]['policy']['trigger']['group-respond-rules']
    assert current['at'] is not disable_rule and current['prefix'] == ['parcel']
    assert request('GET', migration)['needs_migration'] is False
    assert request('POST', migration, json=payload)['applied'] is False
    assert request()['bot']['event_bindings'] == saved


def test_promote_route_policy_moves_the_override_to_the_bot(qa_runner):
    request = _policy_migration_bot(qa_runner, {'output': {'misc': {'at-sender': True}}})
    original = request()['bot']['event_bindings'][0]
    promoted = request('POST', '/upgrade-checks/promote-route-policy')
    assert promoted['route_ids'] == ['legacy']
    after = request()['bot']
    assert after['message_policy']['output']['misc']['at-sender'] is True
    assert after['event_bindings'] == [{key: value for key, value in original.items() if key != 'policy'}]
    assert not after['enable']


def test_http_bot_builtin_commands(runner_client):
    client = runner_client
    token = init_and_auth(client)
    headers = {'Authorization': f'Bearer {token}'}

    def data(response):
        body = response.json()
        assert body['code'] == 0, body
        return body['data']

    data(client.put('/api/v1/workspaces/current/language', headers=headers, json={'language': 'zh_Hans'}))
    pipeline = data(client.post('/api/v1/pipelines', headers=headers, json={'name': 'QA Chat'}))['uuid']
    catalog = data(client.get('/api/v1/platform/bots/_/builtin-commands', headers=headers))['commands']
    assert len(catalog) == 13
    print('catalog:', catalog[0])
    settings = {'denied_reply': 'silent', 'builtin': {}, 'plugin_permissions': {}}
    bot = data(
        client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'adapter': 'http_bot',
                'name': 'QA Bot',
                'enable': True,
                'command_settings': settings,
                'message_policy': {'trigger': {'group-respond-rules': {'enabled': False}}},
                'adapter_config': {'signature_required': False, 'callback_timeout': 2},
                'event_bindings': [
                    {
                        'event_pattern': 'message.received',
                        'target_type': 'pipeline',
                        'target_uuid': pipeline,
                        'filters': [{'field': 'message_text', 'operator': 'contains', 'value': '/new'}],
                    }
                ],
            },
        )
    )['uuid']
    url = f'/api/v1/platform/bots/{bot}'
    stored = data(client.get(url, headers=headers))['bot']['command_settings']
    data(client.post(f'{url}/admins', headers=headers, json={'launcher_type': 'person', 'launcher_id': 'admin'}))
    legacy = client.put(url, headers=headers, json={'command_settings': {**stored, 'admins': ['person_user']}})
    assert legacy.status_code == 200
    data(legacy)
    assert 'admins' not in data(client.get(url, headers=headers))['bot']['command_settings']

    def send(command, sender, group=None):
        response = data(
            client.post(
                f'/bots/{bot}/sync',
                json={
                    'session_id': group or sender,
                    'session_type': 'group' if group else 'person',
                    'sender': {'id': sender},
                    'message': [{'type': 'Plain', 'text': command}],
                },
            )
        )
        text = '\n'.join(part['text'] for part in response['message'] if part.get('type') == 'Plain')
        print(sender, command, repr(text))
        return text

    assert '/help — 列出可用命令' in send('/help', 'user')
    assert 'person_user' in send('/whoami', 'user')
    assert '已开始新会话' in send('/new', 'user')
    assert '机器人：QA Bot' in send('/status', 'admin')
    assert '机器人：QA Bot' in send('/status', 'admin', 'qa-group')
    assert send('/status', 'user', 'qa-group') == ''
    data(client.put(url, headers=headers, json={'command_settings': {'denied_reply': 'notice'}}))
    assert send('/status', 'user', 'qa-group') == '没有执行此操作的权限'

    data(
        client.put(
            url,
            headers=headers,
            json={'command_settings': {'prefixes': ['/', '!'], 'builtin': {'model': {'enabled': True}}}},
        )
    )
    no_route = '当前没有处理这条消息的处理器'
    for group in (None, 'qa-group'):
        assert 'Token 数：' in send('!usage', 'admin', group)
        assert 'LangBot ' in send('!version', 'admin', group)
        assert send('!plugins', 'admin', group)
        for command in ('model', 'tools', 'stop', 'retry', 'undo'):
            assert send('!' + command, 'admin', group) == no_route
        assert send('!version', 'user', group) == '没有执行此操作的权限'


@pytest.mark.parametrize('kind', ['person', 'group'])
def test_agent_stream_policy_callbacks(qa_runner, kind):
    from datetime import datetime
    from tools.cases.lifecycle import CallbackReceiver

    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}

    def create(path, payload):
        reply = client.post('/api/v1/' + path, headers=headers, json=payload).json()
        assert reply['code'] == 0, reply
        return reply['data']['uuid']

    agent = create(
        'agents',
        {
            'kind': 'agent',
            'name': 'Streaming QA',
            'supported_event_patterns': ['message.*'],
            'config': {
                'runner': {'id': QA_RUNNER_ID},
                'runner_config': {QA_RUNNER_ID: {}},
                'allowed_platform_tools': ['event_reply', 'platform_send_message'],
            },
        },
    )
    with CallbackReceiver('qa-sign') as receiver:
        bot = create(
            'platform/bots',
            {
                'name': 'Streaming QA',
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {
                    'signature_required': True,
                    'inbound_secret': 'qa-sign',
                    'callback_url': receiver.url,
                },
                'message_policy': {
                    'trigger': {'group-respond-rules': {'enabled': False}},
                    'output': {
                        'long-text-processing': {'threshold': 2, 'strategy': 'forward'},
                        'force-delay': {'min': 1, 'max': 1},
                        'misc': {'at-sender': True, 'quote-origin': True},
                    },
                },
                'event_bindings': [{'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': agent}],
            },
        )
        receipt = send_bot_text(
            client,
            bot,
            'stream-policy-probe',
            session_id='stream',
            session_type=kind,
            sender={'id': 'user'},
            sync=False,
        )
        records = receiver.wait_final(receipt['accepted_message_id'], 30)
        chunks = [record['payload'] for record in records if record['status'] == 200]
        sent = receiver.wait_final('', 10)[-1]['payload']
        assert sent['session_id'] == 'qa-notifications' and not sent['stream']
        assert [(part['type'], part['text']) for part in sent['message']] == [('Plain', 'proactive text')]
        delay = datetime.fromisoformat(chunks[0]['timestamp']) - datetime.fromisoformat(sent['timestamp'])
        assert delay.total_seconds() >= 1
        assert [chunk['is_final'] for chunk in chunks] == [False, False, True]
        assert all(chunk['stream'] for chunk in chunks)
        assert [[part['text'] for part in chunk['message'] if part['type'] == 'Plain'] for chunk in chunks] == [
            ['first'],
            ['first and last'],
            ['first and last'],
        ]
        for chunk in chunks:
            assert [part['type'] for part in chunk['message']] == (['At', 'Plain'] if kind == 'group' else ['Plain'])
        deadline = time.monotonic() + 15
        while True:
            runs = client.get(f'/api/v1/agents/{agent}/runs', headers=headers).json()['data']['items']
            if runs and runs[0]['status'] == 'completed':
                break
            assert time.monotonic() < deadline, runs
            time.sleep(0.1)


def test_chat_runner_failure_policy(qa_runner, runner_e2e_tmpdir):
    client, token = qa_runner
    chat = create_boundary_pipeline(client, token)
    for mode in ('show-hint', 'show-error', 'hide'):
        created = client.post(
            '/api/v1/platform/bots',
            headers={'Authorization': 'Bearer ' + token},
            json={
                'name': mode,
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign', 'callback_timeout': 2},
                'message_policy': {
                    'trigger': {'group-respond-rules': {'enabled': False}},
                    'output': {
                        'misc': {'exception-handling': mode, 'failure-hint': 'Custom QA hint', 'at-sender': False}
                    },
                },
                'event_bindings': [
                    {'id': 'chat', 'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': chat}
                ],
            },
        ).json()
        assert created['code'] == 0, created
        bot = created['data']['uuid']
        for kind in ('person', 'group'):
            reply = send_bot_text(client, bot, 'error-policy-probe', session_id=mode, session_type=kind)
            parts = reply['message']
            if mode == 'hide':
                assert not parts, parts
                ingress = f'platform:{bot}:{reply["reply_to"]}'
                with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as db:
                    (run_id,) = db.execute(
                        "SELECT run_id FROM agent_run WHERE bot_id=? AND json_extract(metadata_json,'$.ingress_event_id')=?",
                        (bot, ingress),
                    ).fetchone()
                detail = client.get(
                    f'/api/v1/monitoring/executions/agent/{run_id}', headers={'Authorization': 'Bearer ' + token}
                ).json()
                assert detail['code'] == 0, detail
                row = detail['data']['row']
                assert row['status'] == 'failed' and 'QA runner failure' in row['status_reason'], row
                assert any(event['type'] == 'run.failed' for event in detail['data']['events']), detail
            elif mode == 'show-error':
                assert parts == [
                    {
                        'type': 'Plain',
                        'text': f'Agent runner {QA_RUNNER_ID} execution failed: QA runner failure at [URL] token=***',
                    }
                ], parts
            else:
                assert [part['text'] for part in parts] == ['Custom QA hint'], parts


def test_http_agent_message_policy(qa_runner):
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}

    def data(response):
        body = response.json()
        assert body['code'] == 0, body
        return body['data']

    agent = data(
        client.post(
            '/api/v1/agents',
            headers=headers,
            json={
                'kind': 'agent',
                'name': 'Agent policy QA',
                'supported_event_patterns': ['message.*'],
                'config': {'runner': {'id': QA_RUNNER_ID}, 'runner_config': {QA_RUNNER_ID: {}}},
            },
        )
    )['uuid']
    bot = data(
        client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'adapter': 'http_bot',
                'name': 'Agent policy QA',
                'enable': True,
                'adapter_config': {'signature_required': False, 'callback_timeout': 8},
                'event_bindings': [{'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': agent}],
                'message_policy': {
                    'plugins': {'enable_all': False, 'plugins': [{'author': 'e2e', 'name': 'agent-runner-qa'}]},
                    'trigger': {'group-respond-rules': {'enabled': True, 'prefix': [], 'random': 0, 'at': True}},
                },
            },
        )
    )['uuid']

    def send(text, kind='person'):
        result = data(
            client.post(
                f'/bots/{bot}/sync',
                json={'session_id': 'agent-policy', 'session_type': kind, 'message': [{'type': 'Plain', 'text': text}]},
            )
        )
        return [part['text'] for part in result['message'] if part['type'] == 'Plain']

    assert send('agent-probe intercept') == ['handled before agent']
    assert send('agent-probe blocked', 'group') == []
    assert data(client.get(f'/api/v1/agents/{agent}/runs', headers=headers))['items'] == []
    assert send('agent-probe replace-output') == ['updated output']
    assert send('agent-probe replace-input') == ['e2e echo: updated input']


@pytest.mark.parametrize('kind', ['person', 'group'])
def test_subscription_replies_after_primary_denial(qa_runner, runner_e2e_tmpdir, kind):
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}

    def create(path, payload):
        result = client.post('/api/v1/' + path, headers=headers, json=payload).json()
        assert result['code'] == 0, result
        return result['data']['uuid']

    agent = create(
        'agents',
        {
            'name': 'Primary',
            'kind': 'agent',
            'supported_event_patterns': ['message.*'],
            'config': {'runner': {'id': QA_RUNNER_ID}, 'runner_config': {QA_RUNNER_ID: {}}},
        },
    )
    processor = create(
        'agents',
        {
            'name': 'Subscriber',
            'kind': 'event_processor',
            'component_ref': 'plugin:e2e/agent-runner-qa/welcome',
            'parameters': {'greeting': 'subscriber reply'},
        },
    )
    bot = create(
        'platform/bots',
        {
            'name': 'Subscription QA',
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign', 'callback_timeout': 3},
            'plugin_processors': [{'processor_uuid': processor}],
            'event_bindings': [{'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': agent}],
            'message_policy': {
                'trigger': {'ignore-rules': {'prefix': ['skip:']}, 'group-respond-rules': {'enabled': False}},
                'output': {'misc': {'at-sender': True}},
            },
        },
    )
    for text, expected, code in [
        ('skip: probe', 'ignored', 'message_policy'),
        ('/status', 'completed', 'command_permission_denied'),
    ]:
        reply = send_bot_text(client, bot, text, session_id=kind, session_type=kind, sender={'id': 'tester'})
        parts = reply['message']
        assert [part['type'] for part in parts] == (['At', 'Plain'] if kind == 'group' else ['Plain'])
        assert parts[-1]['text'] == 'subscriber reply'
        with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as database:
            row = database.execute(
                "SELECT metadata_json FROM event_log WHERE bot_id=? AND event_type='message.received' ORDER BY id DESC LIMIT 1",
                (bot,),
            ).fetchone()
        metadata = json.loads(row[0])
        assert metadata['status'] == expected, metadata
        primary, subscription = metadata['routes']
        assert primary['failure_code'] == code
        assert subscription['target_uuid'] == processor and subscription['status'] == 'delivered'
        assert client.get(f'/api/v1/agents/{agent}/runs', headers=headers).json()['data']['items'] == []


@pytest.mark.parametrize('kind', ['person', 'group'])
def test_command_rate_limit_window(runner_client, runner_e2e_tmpdir, kind):
    from concurrent.futures import ThreadPoolExecutor

    client = runner_client
    headers = {'Authorization': 'Bearer ' + init_and_auth(client)}
    window = 8
    result = client.post(
        '/api/v1/platform/bots',
        headers=headers,
        json={
            'name': 'Rate QA',
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign'},
            'message_policy': {
                'trigger': {'group-respond-rules': {'enabled': False}},
                'safety': {
                    'rate-limit': {'enabled': True, 'strategy': 'drop', 'window-length': window, 'limitation': 2}
                },
            },
        },
    ).json()
    assert result['code'] == 0, result
    bot = result['data']['uuid']

    def send(index):
        send_bot_text(client, bot, f'/whoami {index}', session_id='rate', session_type=kind, sync=False)

    def routes(count):
        end = time.monotonic() + 12
        with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as database:
            while True:
                records = [
                    json.loads(row[0]).get('routes')
                    for row in database.execute(
                        "SELECT metadata_json FROM event_log WHERE bot_id=? AND event_type='message.received' ORDER BY id",
                        (bot,),
                    )
                ]
                if len(records) == count and all(records):
                    return [record[0] for record in records]
                assert time.monotonic() < end, records
                time.sleep(0.1)

    time.sleep(window - time.time() % window + 0.05)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(send, range(3)))
    burst = routes(3)
    assert sum(route['status'] == 'delivered' for route in burst) == 2, burst
    assert [route['policy_item'] for route in burst if route['status'] == 'discarded'] == ['rate-limit']
    time.sleep(window - time.time() % window + 0.05)
    send(3)
    assert routes(4)[-1]['status'] == 'delivered'


def test_command_processor_collision_and_instance_parameters(qa_runner, runner_e2e_tmpdir):
    from tools.base.http_bot import signed_headers

    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    plugin = 'e2e/agent-runner-qa'

    def data(response):
        result = response.json()
        assert result['code'] == 0, result
        return result['data']

    for label in ('first', 'second'):
        instance = data(
            client.post(
                '/api/v1/agents',
                headers=headers,
                json={
                    'name': label,
                    'kind': 'command_processor',
                    'component_ref': 'plugin:' + plugin,
                    'parameters': {'whoami': {'identity': label}},
                },
            )
        )['uuid']
        processors = [{'processor_uuid': instance}]
        bot = data(
            client.post(
                '/api/v1/platform/bots',
                headers=headers,
                json={
                    'name': label,
                    'adapter': 'http_bot',
                    'enable': True,
                    'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign'},
                    'command_settings': {'processors': processors},
                    'message_policy': {
                        'trigger': {'group-respond-rules': {'enabled': False}},
                        'plugins': {'enable_all': False, 'plugins': [{'author': 'e2e', 'name': 'agent-runner-qa'}]},
                    },
                },
            )
        )['uuid']
        runs_url = f'/api/v1/agents/{instance}/runs'
        for builtin in (True, False):
            if not builtin:
                data(
                    client.put(
                        f'/api/v1/platform/bots/{bot}',
                        headers=headers,
                        json={
                            'command_settings': {'processors': processors, 'builtin': {'whoami': {'enabled': False}}},
                        },
                    )
                )
            for kind in ('person', 'group'):
                body = json.dumps(
                    {
                        'session_type': kind,
                        'session_id': label,
                        'sender_id': label,
                        'message': [{'type': 'Plain', 'text': '/whoami'}],
                    }
                ).encode()
                reply = data(client.post(f'/bots/{bot}/sync', content=body, headers=signed_headers(body, 'qa-sign')))
                text = ''.join(part['text'] for part in reply['message'] if part['type'] == 'Plain')
                assert (label in text and 'plugin:' not in text) if builtin else text == 'plugin:' + label, text
                with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as db:
                    row = db.execute(
                        'SELECT metadata_json FROM event_log WHERE bot_id=? AND event_id=?',
                        (bot, f'platform:{bot}:{reply["reply_to"]}'),
                    ).fetchone()
                assert row
                routes = json.loads(row[0])['routes']
                assert [(route['target_type'], route['target_uuid'], route['status']) for route in routes] == [
                    ('builtin_command', 'whoami', 'delivered')
                    if builtin
                    else ('plugin_command', plugin + '/whoami', 'delivered')
                ], routes
            runs = data(client.get(runs_url, headers=headers))['items']
            assert len(runs) == (0 if builtin else 2), runs
            for run in runs:
                assert run['binding_id'] == 'command_processor:' + instance and run['status'] == 'completed', run
                events = data(client.get(runs_url + '/' + run['run_id'] + '/events', headers=headers))['items']
                assert [event['data']['text'] for event in events if event['type'] == 'command.output'] == [
                    'plugin:' + label
                ]


def test_event_processor_real_runtime_logs_actions_and_instance_isolation(
    qa_runner,
):
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    metadata_response = client.get('/api/v1/agents/_/metadata', headers=headers).json()
    assert metadata_response['code'] == 0, metadata_response
    metadata = metadata_response['data']
    ref = 'plugin:e2e/agent-runner-qa/welcome'
    assert any(item['id'] == ref for item in metadata['event_processors']), metadata
    assert ref not in wait_for_runner(client, token)
    created = []
    for name in ('First', 'Second'):
        response = client.post(
            '/api/v1/agents',
            headers=headers,
            json={
                'kind': 'event_processor',
                'name': name,
                'component_ref': ref,
                'parameters': {'greeting': name},
            },
        ).json()
        assert response['code'] == 0, response
        created.append(response['data']['uuid'])
    for processor_id in created:
        page = client.get(f'/api/v1/agents/{processor_id}/runs', headers=headers).json()
        assert page['data']['items'] == [], page
    result = client.post(
        f'/api/v1/agents/{created[0]}/debug',
        headers=headers,
        json={
            'event_type': 'group.member_joined',
            'data': {'member': {'id': 'member-1', 'nickname': 'Tester'}, 'group': {'id': 'group-1'}},
        },
    ).json()
    assert result['code'] == 0, result
    logs = [event['data']['text'] for event in result['data']['execution_events'] if event['type'] == 'processor.log']
    assert logs == ['Handling member-1', 'Reply simulated: True'], result
    actions = [event for event in result['data']['execution_events'] if event['type'] == 'tool.call.completed']
    assert len(actions) == 1, result
    assert actions[0]['data']['tool_name'] == 'event_reply'
    assert actions[0]['data']['result']['mock'] is True
    assert result['data']['final_text'] == '', result
    page = client.get(f'/api/v1/agents/{created[0]}/runs', headers=headers).json()['data']
    assert len(page['items']) == 1, page
    run = page['items'][0]
    assert run['status'] == 'completed', run
    assert run['metadata']['input_event']['member']['id'] == 'member-1'
    trace = client.get(f'/api/v1/agents/{created[0]}/runs/{run["run_id"]}/events', headers=headers).json()
    assert trace['code'] == 0, trace
    assert any(item['type'] == 'processor.log' for item in trace['data']['items']), trace
    foreign = client.get(f'/api/v1/agents/{created[1]}/runs/{run["run_id"]}/events', headers=headers)
    assert foreign.status_code == 400
    assert client.get(f'/api/v1/agents/{created[1]}/runs', headers=headers).json()['data']['items'] == []


def test_chat_normal_hook_execution_owner(qa_runner, runner_e2e_tmpdir):
    client, token = qa_runner
    headers = {'Authorization': 'Bearer ' + token}
    chat = create_boundary_pipeline(client, token)
    response = client.post(
        '/api/v1/platform/bots',
        headers=headers,
        json={
            'name': 'Chat hook attribution',
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign'},
            'event_bindings': [
                {'id': 'chat', 'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': chat}
            ],
            'message_policy': {
                'trigger': {'group-respond-rules': {'enabled': False}},
                'output': {'misc': {'at-sender': False}},
            },
        },
    ).json()
    assert response['code'] == 0, response
    bot = response['data']['uuid']
    for kind in ('person', 'group'):
        for intercepted in (True, False):
            normal = kind.title() + 'NormalMessageReceived'
            text = 'trace-hook:chat:' + normal if intercepted else 'ordinary ' + kind
            reply = send_bot_text(client, bot, text, session_id='chat-hooks', session_type=kind)
            expected = kind.title() + 'MessageReceived > ' + normal if intercepted else 'e2e echo: ' + text
            assert reply['message'] == [{'type': 'Plain', 'text': expected}], reply
            event_id = f'platform:{bot}:{reply["reply_to"]}'
            with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as db:
                (message_id,) = db.execute(
                    "SELECT id FROM monitoring_messages WHERE event_id=? AND bot_id=? AND role='user'", (event_id, bot)
                ).fetchone()
                deadline = time.monotonic() + 10
                while True:
                    detail = client.get(f'/api/v1/monitoring/executions/pipeline/{message_id}', headers=headers).json()
                    assert detail['code'] == 0, detail
                    row = detail['data']['row']
                    if row['status'] != 'pending' or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                assert row['status'] == 'success', row
                runs = db.execute(
                    "SELECT status FROM agent_run WHERE bot_id=? AND json_extract(metadata_json, '$.ingress_event_id')=?",
                    (bot, event_id),
                ).fetchall()
            assert runs == ([] if intercepted else [('completed',)]), runs
            assert (row['event_id'], row['handling'], row['handled_by'], row['runner_id']) == (
                event_id,
                'plugin' if intercepted else 'ai',
                'plugin:e2e/agent-runner-qa' if intercepted else 'runner:' + QA_RUNNER_ID,
                None if intercepted else QA_RUNNER_ID,
            ), row


def test_dashboard_chat_uses_neutral_policy(qa_runner, runner_e2e_tmpdir):
    from websockets.sync.client import connect

    client, token = qa_runner
    pipeline = create_boundary_pipeline(client, token)
    created = client.post(
        '/api/v1/platform/bots',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'name': 'Debug policy comparison',
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign', 'callback_timeout': 3},
            'event_bindings': [
                {'id': 'chat', 'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': pipeline}
            ],
            'message_policy': {
                'trigger': {'group-respond-rules': {'enabled': False}, 'ignore-rules': {'prefix': ['ignored:']}},
                'output': {
                    'long-text-processing': {'strategy': 'forward', 'threshold': 8},
                    'misc': {'at-sender': False, 'quote-origin': True},
                },
            },
        },
    ).json()
    assert created['code'] == 0, created
    bot = created['data']['uuid']
    with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as db:
        (workspace,) = db.execute('SELECT workspace_uuid FROM bots WHERE uuid=?', (bot,)).fetchone()
        for kind in ('person', 'group'):
            uri = f'ws://127.0.0.1:{client.base_url.port}/api/v1/pipelines/{pipeline}/ws/connect?session_type={kind}'
            with connect(uri, origin=str(client.base_url).rstrip('/'), proxy=None) as dashboard:
                dashboard.send(json.dumps({'type': 'authenticate', 'token': token, 'workspace_uuid': workspace}))
                assert json.loads(dashboard.recv(timeout=10))['type'] == 'connected'
                for text in [f'ignored: {kind}', f'normal {kind}']:
                    chain = [{'type': 'Plain', 'text': text}]
                    reply = send_bot_text(client, bot, text, session_id='policy', session_type=kind)
                    parts = reply['message']
                    row = db.execute(
                        'SELECT metadata_json FROM event_log WHERE bot_id=? AND event_id=?',
                        (bot, f'platform:{bot}:{reply["reply_to"]}'),
                    ).fetchone()
                    metadata = json.loads(row[0])
                    if text.startswith('ignored:'):
                        assert not parts and (metadata['status'], metadata['policy_item']) == (
                            'ignored',
                            'ignore-rules',
                        ), metadata
                    else:
                        assert [part['type'] for part in parts] == ['Forward'], (parts, metadata)
                        actions = [
                            action for event in metadata.get('policy_events', []) for action in event.get('actions', [])
                        ]
                        assert {'kind': 'quote'} in actions and {
                            'kind': 'long_text',
                            'strategy': 'forward',
                        } in actions, metadata

                    dashboard.send(json.dumps({'type': 'message', 'message': chain, 'stream': False}))
                    frame = json.loads(dashboard.recv(timeout=20))
                    assert frame['type'] == 'user_message', frame
                    frame = json.loads(dashboard.recv(timeout=20))
                    assert frame['type'] == 'response', frame
                    assert frame['data']['message_chain'] == [{'type': 'Plain', 'text': f'e2e echo: {text}'}], frame


def test_onebot_native_quote(qa_runner, runner_e2e_tmpdir):
    from websockets.sync.client import connect

    from tests.unit_tests.platform.onebot_mock import OneBotMock

    client, token = qa_runner

    def create(path, payload):
        result = client.post('/api/v1/' + path, headers={'Authorization': 'Bearer ' + token}, json=payload).json()
        assert result['code'] == 0, result
        return result['data']['uuid']

    chat = create_boundary_pipeline(client, token)
    agent = create(
        'agents',
        {
            'kind': 'agent',
            'name': 'Quote QA',
            'supported_event_patterns': ['message.*'],
            'config': {'runner': {'id': QA_RUNNER_ID}, 'runner_config': {QA_RUNNER_ID: {}}},
        },
    )
    peer = OneBotMock()
    message_id = 7000
    for route, target in [('pipeline', chat), ('agent', agent)]:
        for quote in (False, True):
            bot = create(
                'platform/bots',
                {
                    'name': f'Quote {route} {quote}',
                    'adapter': 'onebot-v11',
                    'enable': True,
                    'adapter_config': {'connection_mode': 'reverse_ws', 'access-token': 'onebot-qa', 'self_id': '42'},
                    'message_policy': {
                        'trigger': {'group-respond-rules': {'enabled': False}},
                        'output': {'misc': {'at-sender': False, 'quote-origin': quote}},
                    },
                    'event_bindings': [
                        {
                            'id': 'reply',
                            'event_pattern': 'message.received',
                            'target_type': route,
                            'target_uuid': target,
                        }
                    ],
                },
            )
            uri = f'ws://127.0.0.1:{client.base_url.port}/bots/{bot}/onebot/v11/ws'
            with connect(
                uri,
                proxy=None,
                additional_headers={
                    'Authorization': 'Bearer onebot-qa',
                    'X-Self-ID': '42',
                    'X-Client-Role': 'Universal',
                },
            ) as socket_peer:
                for kind in ('private', 'group'):
                    for text in ['echo', '/whoami'] if route == 'pipeline' else ['echo']:
                        message_id += 1
                        incoming = peer.message(
                            kind,
                            'friend' if kind == 'private' else 'normal',
                            [{'type': 'text', 'data': {'text': text}}],
                        )
                        socket_peer.send(
                            json.dumps(
                                incoming | {'message_id': message_id, 'raw_message': text, 'time': int(time.time())}
                            )
                        )
                        deadline = time.monotonic() + 30
                        while True:
                            request = json.loads(socket_peer.recv(timeout=max(0, deadline - time.monotonic())))
                            socket_peer.send(json.dumps(peer.handle(request) | {'echo': request['echo']}))
                            if request['action'] in ('send_msg', 'send_private_msg', 'send_group_msg'):
                                break
                        parts = request['params']['message']
                        assert [str(part['data']['id']) for part in parts if part['type'] == 'reply'] == (
                            [str(message_id)] if quote else []
                        ), (route, kind, text, request)
                        reply = ''.join(part['data']['text'] for part in parts if part['type'] == 'text')
                        assert '10001' in reply if text == '/whoami' else reply == 'e2e echo: echo', request
                        # Closing the socket after the send action cancels OneBot's event consumer.
                        # Keep the peer connected until Core has persisted the route outcome.
                        with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as db:
                            while True:
                                row = db.execute(
                                    'SELECT metadata_json FROM event_log WHERE event_id=? AND bot_id=?',
                                    (f'platform:{bot}:{message_id}', bot),
                                ).fetchone()
                                metadata = json.loads(row[0]) if row else {}
                                if metadata.get('routes'):
                                    break
                                assert time.monotonic() < deadline, (route, kind, text, message_id, metadata)
                                time.sleep(0.05)
                        assert metadata['routes'][0]['status'] == 'delivered', metadata
                        actions = [
                            action for event in metadata.get('policy_events', []) for action in event.get('actions', [])
                        ]
                        assert ({'kind': 'quote'} in actions) == quote, metadata


def test_onebot_policy_only_applies_to_messages(qa_runner, runner_e2e_tmpdir):
    from websockets.sync.client import connect
    from tests.unit_tests.platform.onebot_mock import OneBotMock

    client, token = qa_runner

    def create(path, payload):
        result = client.post('/api/v1/' + path, headers={'Authorization': 'Bearer ' + token}, json=payload).json()
        assert result['code'] == 0, result
        return result['data']['uuid']

    agent = create(
        'agents',
        {
            'name': 'Event scope',
            'kind': 'agent',
            'supported_event_patterns': ['*'],
            'config': {
                'runner': {'id': QA_RUNNER_ID},
                'runner_config': {QA_RUNNER_ID: {}},
                'allowed_platform_tools': ['event_reply'],
            },
        },
    )
    bot = create(
        'platform/bots',
        {
            'name': 'Event scope',
            'enable': True,
            'adapter': 'onebot-v11',
            'adapter_config': {'connection_mode': 'reverse_ws', 'access-token': 'qa-token', 'self_id': '42'},
            'event_bindings': [
                {'event_pattern': pattern, 'target_type': 'agent', 'target_uuid': agent}
                for pattern in ('message.received', 'group.member_joined')
            ],
            'message_policy': {
                'trigger': {'access-control': {'mode': 'blacklist', 'blacklist': ['group_20001']}},
                'output': {
                    'misc': {'at-sender': True},
                    'long-text-processing': {'strategy': 'forward', 'threshold': 1},
                },
            },
        },
    )
    peer = OneBotMock()
    uri = f'ws://127.0.0.1:{client.base_url.port}/bots/{bot}/onebot/v11/ws'
    with connect(
        uri,
        proxy=None,
        additional_headers={'Authorization': 'Bearer qa-token', 'X-Self-ID': '42', 'X-Client-Role': 'Universal'},
    ) as wire:
        wire.send(json.dumps(peer.message('group', 'normal')))
        wire.send(
            json.dumps(
                {
                    'time': int(time.time()),
                    'post_type': 'notice',
                    'notice_type': 'group_increase',
                    'sub_type': 'approve',
                    'group_id': 20001,
                    'self_id': 42,
                    'user_id': 10001,
                    'operator_id': 10002,
                }
            )
        )
        deadline = time.monotonic() + 30
        with contextlib.closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as db:
            delivered = []
            while time.monotonic() < deadline:
                try:
                    request = json.loads(wire.recv(timeout=0.2))
                except TimeoutError:
                    pass
                else:
                    wire.send(json.dumps(peer.handle(request) | {'echo': request['echo']}))
                    if request['action'] in ('send_msg', 'send_group_msg'):
                        delivered.append(request['params']['message'])
                rows = {
                    kind: json.loads(raw)
                    for kind, raw in db.execute(
                        'SELECT event_type,metadata_json FROM event_log WHERE bot_id=? AND event_id LIKE ?',
                        (bot, 'platform:%'),
                    )
                }
                if (
                    delivered
                    and rows.get('group.member_joined', {}).get('routes')
                    and rows.get('message.received', {}).get('routes')
                ):
                    break
        assert {'message.received', 'group.member_joined'} <= rows.keys(), (rows, delivered)
        assert rows['message.received']['routes'][0]['policy_item'] == 'access-control', rows
        assert rows['group.member_joined']['routes'][0]['status'] == 'delivered', rows
        assert not rows['group.member_joined'].get('policy_events'), rows
        (parts,) = delivered
        assert parts == [{'type': 'text', 'data': {'text': 'Welcome to the group'}}], parts


def _pipeline_failure_diagnostics(directory, pipeline_id):
    with contextlib.closing(sqlite3.connect(directory / 'data' / 'langbot.db')) as connection:
        messages = connection.execute(
            'SELECT status, level, runner_name FROM monitoring_messages WHERE pipeline_id = ?',
            (pipeline_id,),
        ).fetchall()
        calls = connection.execute(
            'SELECT status, error_message FROM monitoring_llm_calls WHERE pipeline_id = ?',
            (pipeline_id,),
        ).fetchall()
        runs = connection.execute(
            'SELECT status, status_reason FROM agent_run WHERE binding_id = ?',
            (pipeline_id,),
        ).fetchall()
        errors = connection.execute(
            'SELECT error_type, error_message, stack_trace FROM monitoring_errors WHERE pipeline_id = ?',
            (pipeline_id,),
        ).fetchall()
    diagnostic = {'messages': messages, 'calls': calls, 'runs': runs, 'errors': errors}
    target = find_project_root() / '.qa' / 'lang54' / 'pipeline-failure.json'
    target.write_text(json.dumps(diagnostic, indent=2), encoding='utf-8')
    return diagnostic


def test_mixed_plugin_runner_does_not_authorize_extensions(qa_runner, runner_e2e_tmpdir):
    runner_client, token = qa_runner
    pipeline_id = create_boundary_pipeline(runner_client, token)
    headers = {'Authorization': f'Bearer {token}'}

    def run(text):
        response = runner_client.post(
            f'/api/v1/pipelines/{pipeline_id}/run', headers=headers, json={'message': text}
        ).json()
        assert response['code'] == 0, response
        if response['data']['status'] != 'completed':
            pytest.fail(
                f'{response}\nPersisted diagnostics: {_pipeline_failure_diagnostics(runner_e2e_tmpdir, pipeline_id)}'
            )
        return response['data']['reply']

    enabled = json.loads(run('boundary probe enabled'))
    assert enabled['listener_hits'] > 0, enabled
    assert any('qa_boundary_tool' in name for name in enabled['tool_names']), enabled
    assert enabled['tool_denied'] is False, enabled
    assert run('/qa_boundary_command') == 'e2e echo: /qa_boundary_command'
    last_enabled = json.loads(run('boundary probe before disabling'))
    disabled = runner_client.put(
        f'/api/v1/pipelines/{pipeline_id}/extensions',
        headers=headers,
        json={
            'enable_all_plugins': False,
            'bound_plugins': [],
            'enable_all_mcp_servers': False,
            'bound_mcp_servers': [],
            'enable_all_skills': False,
            'bound_skills': [],
        },
    ).json()
    assert disabled['code'] == 0, disabled
    restricted = json.loads(run('boundary probe disabled'))
    assert restricted['listener_hits'] == last_enabled['listener_hits'], restricted
    assert not any('qa_boundary_tool' in name for name in restricted['tool_names']), restricted
    assert restricted['tool_denied'] is True, restricted
    assert run('/qa_boundary_command') == 'e2e echo: /qa_boundary_command'


def test_chromium_pipeline_save_copy_execute_real_runtime(qa_runner, runner_e2e_tmpdir):
    runner_client, token = qa_runner
    pipeline_id = create_boundary_pipeline(runner_client, token)
    headers = {'Authorization': f'Bearer {token}'}
    response = runner_client.put(
        f'/api/v1/pipelines/{pipeline_id}/extensions',
        headers=headers,
        json={
            'enable_all_plugins': False,
            'bound_plugins': [],
            'enable_all_mcp_servers': False,
            'bound_mcp_servers': [],
            'enable_all_skills': False,
            'bound_skills': [],
        },
    ).json()
    assert response['code'] == 0, response
    env = os.environ.copy()
    env.update(
        {
            'LANGBOT_RUNNER_API_URL': str(runner_client.base_url).rstrip('/'),
            'LANGBOT_RUNNER_WEB_PORT': str(free_port()),
            'LANGBOT_RUNNER_TOKEN': token,
            'LANGBOT_RUNNER_PIPELINE_ID': pipeline_id,
            'LANGBOT_RUNNER_BROWSER_OUTPUT': str(runner_e2e_tmpdir / 'browser-results'),
        }
    )
    browser = subprocess.Popen(
        ['node', 'node_modules/@playwright/test/cli.js', 'test', '--config=playwright.runner-runtime.config.ts'],
        cwd=find_project_root() / 'web',
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = browser.communicate(timeout=300)
        assert browser.returncode == 0, f'Chromium real-stack E2E:\n{stdout}\n{stderr}'
        print(stdout)
    finally:
        try:
            os.killpg(browser.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            browser.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(browser.pid, signal.SIGKILL)
            browser.wait(timeout=5)


def test_broadcast_reaches_only_the_selected_pipeline_and_disconnect_is_visible(qa_runner):
    from websockets.sync.client import connect
    from tests.e2e.test_external_runners_protocol_e2e import api

    client, token = qa_runner
    client.headers['Authorization'] = f'Bearer {token}'
    current = api(client.get('/api/v1/workspaces/current'))['workspace']
    workspace = current['uuid']
    detail = api(client.get(f'/api/v1/workspaces/{workspace}'))['workspace']
    assert (detail['uuid'], detail['name']) == (workspace, current['name'])
    roots = [f'/api/v1/pipelines/{create_boundary_pipeline(client, token)}/ws' for _ in range(2)]

    def connections(root):
        return api(client.get(root + '/connections'))['connections']

    with contextlib.ExitStack() as stack:
        peers = []
        for root, kind in zip(roots, ('person', 'group'), strict=True):
            uri = f'ws://127.0.0.1:{client.base_url.port}{root}/connect?session_type={kind}'
            peer = stack.enter_context(connect(uri, origin=str(client.base_url).rstrip('/'), proxy=None))
            peer.send(json.dumps({'type': 'authenticate', 'token': token, 'workspace_uuid': workspace}))
            welcome = json.loads(peer.recv(timeout=10))
            assert welcome['type'] == 'connected'
            (row,) = connections(root)
            assert row['is_active'] and row['session_type'] == kind
            assert row['connection_id'] == welcome['connection_id']
            peers.append(peer)
        # A second delivery is an ordering fence on each receive queue.
        # A broadcast leaked to the other pipeline would arrive before its own message.
        for root, text in zip(roots, ('parcel arrived', 'delivery window'), strict=True):
            api(client.post(root + '/broadcast', json={'message': text}))
        for peer, text in zip(peers, ('parcel arrived', 'delivery window'), strict=True):
            event = json.loads(peer.recv(timeout=10))
            assert (event['type'], event['message']) == ('broadcast', text)
            peer.send(json.dumps({'type': 'ping'}))
            assert json.loads(peer.recv(timeout=10))['type'] == 'pong'
    deadline = time.monotonic() + 10
    while any(connections(root) for root in roots):
        assert time.monotonic() < deadline, 'Disconnected dashboard still listed'
        time.sleep(0.1)
