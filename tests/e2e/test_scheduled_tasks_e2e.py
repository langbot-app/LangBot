"""Scheduled task lifecycle across Core HTTP, MCP, an installed plugin and lbctl."""

import asyncio
import datetime as dt
import json
import os
import secrets
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from textwrap import dedent

import pytest

from tests.e2e.test_mcp_server_e2e import (
    mcp_credentials,
    mcp_e2e_port,
    mcp_e2e_tmpdir as _mcp_e2e_tmpdir,
    mcp_http_client,
    mcp_langbot_process,
    mcp_session,
    tool_json,
)
from tests.e2e.test_runner_plugin_runtime import (
    _init_and_auth,
    _install_qa_plugin,
    runner_client,
    runner_e2e_config_path,
    runner_e2e_port,
    runner_e2e_tmpdir as _runner_e2e_tmpdir,
    runner_langbot_process,
    runner_runtime_ports,
    runner_runtime_process,
)

from tools.cases.lifecycle import CallbackReceiver

# Pytest discovers the imported process fixtures and their dependencies by name.
# ruff: noqa: F401, F811
pytestmark = pytest.mark.e2e

SCHEDULES = '/api/v1/schedules'
INTERVAL = {'schedule_type': 'interval', 'interval_seconds': 86400}
# A missing delivery target has a deterministic terminal result without an external IM service.
MESSAGE = {
    'type': 'bot_message',
    'bot_uuid': '00000000-0000-4000-8000-000000000001',
    'target': {'target_type': 'person', 'target_id': 'e2e'},
    'message_chain': [{'type': 'Plain', 'text': 'scheduled message'}],
}


def _export_service_logs(work_dir, prefix):
    configured = os.environ.get('LANGBOT_SCHEDULE_E2E_LOG_DIR')
    if configured:
        destination = Path(configured)
        destination.mkdir(parents=True, exist_ok=True)
        for log in work_dir.glob('*.log'):
            shutil.copyfile(log, destination / f'{prefix}-{log.name}')


@pytest.fixture(scope='module')
def mcp_e2e_tmpdir(_mcp_e2e_tmpdir):
    yield _mcp_e2e_tmpdir
    _export_service_logs(_mcp_e2e_tmpdir, 'mcp')


@pytest.fixture(scope='session')
def runner_e2e_tmpdir(_runner_e2e_tmpdir):
    # The process fixtures stop before this teardown and the source directory is still available.
    yield _runner_e2e_tmpdir
    _export_service_logs(_runner_e2e_tmpdir, 'runner')


def _data(response):
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['code'] == 0, payload
    return payload['data']


@pytest.fixture
def owner(mcp_credentials):
    return {
        'Authorization': mcp_credentials['owner_authorization'],
        'X-Workspace-Id': mcp_credentials['workspace_uuid'],
    }


def _tasks(client, headers, **filters):
    return {row['uuid']: row for row in _data(client.get(SCHEDULES, headers=headers, params=filters))['schedules']}


def _terminal_run(client, headers, task_id, run_id):
    deadline = time.monotonic() + 30
    while True:
        runs = _data(client.get(f'{SCHEDULES}/{task_id}/runs', headers=headers))['runs']
        for run in runs:
            if run['uuid'] == run_id and run['status'] in {
                'completed',
                'failed',
                'skipped',
                'cancelled',
                'interrupted',
            }:
                assert run['task_uuid'] == task_id and run['trigger_source'] == 'manual', run
                assert run['finished_at'], run
                return run
        assert time.monotonic() < deadline, (task_id, run_id, runs)
        time.sleep(0.2)


@pytest.fixture
def message_delivery(mcp_http_client, owner):
    secret = secrets.token_urlsafe(32)
    with CallbackReceiver(secret) as receiver:
        bot = {
            'name': 'Schedule delivery',
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'inbound_secret': secret, 'outbound_secret': secret, 'callback_url': receiver.url},
        }
        bot_id = _data(mcp_http_client.post('/api/v1/platform/bots', headers=owner, json=bot))['uuid']
        try:
            yield {**MESSAGE, 'bot_uuid': bot_id}, receiver
        finally:
            _data(mcp_http_client.delete(f'/api/v1/platform/bots/{bot_id}', headers=owner))


def _assert_delivered(receiver, run):
    assert run['status'] == 'completed', (
        f'status={run.get("status")} reason={run.get("status_reason")} '
        f'code={run.get("error_code")} error={run.get("error_message")}'
    )
    payload = receiver.wait_final(reply_to='', timeout=15)[-1]['payload']
    assert payload['session_id'] == MESSAGE['target']['target_id']
    assert payload['message'] == MESSAGE['message_chain']


def _assert_preview(result):
    first, second = map(dt.datetime.fromisoformat, result['next_runs'])
    assert second - first == dt.timedelta(days=1)


def test_rest_schedule_lifecycle(mcp_http_client, owner):
    client = mcp_http_client
    _assert_preview(_data(client.post(f'{SCHEDULES}/preview', headers=owner, json={**INTERVAL, 'count': 2})))
    once_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
    ids = {}
    for spec in (
        {'schedule_type': 'cron', 'cron_expression': f'0 12 {once_at.day} {once_at.month} *'},
        INTERVAL,
        {'schedule_type': 'once', 'run_at': once_at.isoformat()},
    ):
        kind = spec['schedule_type']
        row = _data(client.post(SCHEDULES, headers=owner, json={**spec, 'name': kind, 'action_spec': MESSAGE}))
        ids[kind] = row['uuid']
        task = _data(client.get(f'{SCHEDULES}/{row["uuid"]}', headers=owner))
        assert (task['schedule_type'], task['name'], task['status']) == (kind, kind, 'active')
        assert task['next_run_at']

    listed = _tasks(client, owner)
    assert all(listed[task_id]['recent_runs_json'] == [] for task_id in ids.values())
    task_id = ids['interval']
    path = f'{SCHEDULES}/{task_id}'
    _data(client.put(path, headers=owner, json={'name': 'renamed'}))
    assert _data(client.get(path, headers=owner))['name'] == 'renamed'
    for action, status in [('pause', 'paused'), ('resume', 'active')]:
        _data(client.post(f'{path}/{action}', headers=owner))
        assert _data(client.get(path, headers=owner))['status'] == status

    run_id = _data(client.post(f'{path}/trigger', headers=owner))['uuid']
    run = _terminal_run(client, owner, task_id, run_id)
    assert (run['status'], run['status_reason']) == ('failed', 'bot_not_found'), run
    history = _tasks(client, owner)[task_id]['recent_runs_json']
    assert [(item['run_uuid'], item['status']) for item in history] == [(run_id, 'failed')]

    _data(client.post(f'{path}/archive', headers=owner))
    assert task_id not in _tasks(client, owner)
    assert _tasks(client, owner, include_archived='true')[task_id]['status'] == 'archived'
    for task_id in ids.values():
        assert _data(client.delete(f'{SCHEDULES}/{task_id}', headers=owner))['deleted'] is True
    assert set(ids.values()).isdisjoint(_tasks(client, owner, include_archived='true'))


@pytest.fixture
def authz_task(mcp_http_client, owner):
    payload = {**INTERVAL, 'name': 'authz', 'action_spec': MESSAGE}
    task_id = _data(mcp_http_client.post(SCHEDULES, headers=owner, json=payload))['uuid']
    try:
        yield task_id
    finally:
        _data(mcp_http_client.delete(f'{SCHEDULES}/{task_id}', headers=owner))


def test_readonly_key_can_read_and_preview(mcp_http_client, mcp_credentials, authz_task):
    key = {'X-API-Key': mcp_credentials['readonly_key']}
    assert _tasks(mcp_http_client, key)[authz_task]['name'] == 'authz'
    assert _data(mcp_http_client.get(f'{SCHEDULES}/{authz_task}', headers=key))['uuid'] == authz_task
    _assert_preview(_data(mcp_http_client.post(f'{SCHEDULES}/preview', headers=key, json={**INTERVAL, 'count': 2})))


@pytest.mark.parametrize('action', ['create', 'update', 'pause', 'trigger', 'delete'])
def test_readonly_key_cannot_mutate(mcp_http_client, mcp_credentials, owner, authz_task, action):
    client = mcp_http_client
    path = f'{SCHEDULES}/{authz_task}'
    method, url, body = {
        'create': ('POST', SCHEDULES, {**INTERVAL, 'name': 'denied', 'action_spec': MESSAGE}),
        'update': ('PUT', path, {'name': 'denied'}),
        'pause': ('POST', f'{path}/pause', None),
        'trigger': ('POST', f'{path}/trigger', None),
        'delete': ('DELETE', path, None),
    }[action]
    before = set(_tasks(client, owner))
    response = client.request(method, url, headers={'X-API-Key': mcp_credentials['readonly_key']}, json=body)
    assert response.status_code == 403, response.text
    tasks = _tasks(client, owner)
    assert tasks.keys() == before
    assert (tasks[authz_task]['name'], tasks[authz_task]['status']) == ('authz', 'active')
    assert _data(client.get(f'{path}/runs', headers=owner))['runs'] == []


@pytest.mark.asyncio
async def test_mcp_schedule_lifecycle(mcp_e2e_port, mcp_credentials, mcp_http_client, owner, message_delivery):
    message, receiver = message_delivery
    async with mcp_session(mcp_e2e_port, mcp_credentials['owner_key']) as session:

        async def call(tool, **args):
            return tool_json(await session.call_tool(tool, args))

        _assert_preview(await call('preview_schedule', schedule_data=INTERVAL, count=2))
        row = await call('create_schedule', schedule_data={**INTERVAL, 'name': 'mcp', 'action_spec': message})
        task_id = row['uuid']
        target = {'schedule_uuid': task_id}
        assert task_id in {task['uuid'] for task in await call('list_schedules')}
        assert (await call('get_schedule', **target))['name'] == 'mcp'
        for tool, status in [('pause_schedule', 'paused'), ('resume_schedule', 'active')]:
            assert (await call(tool, **target))['status'] == status
            assert _tasks(mcp_http_client, owner)[task_id]['status'] == status

        run_id = (await call('trigger_schedule', **target))['uuid']
        run = await asyncio.to_thread(_terminal_run, mcp_http_client, owner, task_id, run_id)
        await asyncio.to_thread(_assert_delivered, receiver, run)
        [reported] = await call('list_schedule_runs', **target)
        assert (reported['uuid'], reported['status']) == (run_id, run['status'])
        assert await call('delete_schedule', **target) is True
        assert task_id not in _tasks(mcp_http_client, owner, include_archived='true')


def test_plugin_upserts_and_receives_scheduled_callback(runner_client, tmp_path):
    package = tmp_path / 'schedule-probe.zip'
    with zipfile.ZipFile(package, 'w') as archive:
        archive.writestr(
            'manifest.yaml',
            dedent("""\
            apiVersion: langbot/v1
            kind: Plugin
            metadata:
              author: e2e
              name: schedule-probe
              version: 0.1.0
              label: {en_US: Schedule probe}
            spec:
              config: []
              components: {}
              permissions:
                workspace_operations: [schedule.self.upsert]
            execution:
              python: {path: main.py, attr: ScheduleProbe}
        """),
        )
        archive.writestr(
            'main.py',
            dedent("""\
            from langbot_plugin.api.definition.plugin import BasePlugin

            class ScheduleProbe(BasePlugin):
                async def initialize(self):
                    await self.schedules.upsert(
                        'ping', handler_key='e2e_ping', schedule_type='interval',
                        interval_seconds=86400, payload={'greeting': 'pong'},
                    )

                @BasePlugin.schedule_handler('e2e_ping')
                async def ping(self, context):
                    return f'{context.payload["greeting"]}:{context.task_uuid}:{context.run_uuid}'
        """),
        )

    token = _init_and_auth(runner_client)
    headers = {'Authorization': f'Bearer {token}'}
    _install_qa_plugin(runner_client, token, package, runner_id='plugin:e2e/schedule-probe')
    deadline = time.monotonic() + 60
    while True:
        tasks = _tasks(runner_client, headers, owner_type='plugin')
        matches = [
            task
            for task in tasks.values()
            if task['owner_key'] == 'ping' and task['action_spec']['handler_key'] == 'e2e_ping'
        ]
        if matches:
            break
        assert time.monotonic() < deadline, ('Plugin did not register its schedule', tasks)
        time.sleep(0.2)
    [task] = matches
    assert task['owner_type'] == 'plugin'
    assert task['owner_ref'] == task['action_spec']['installation_uuid']
    task_id = task['uuid']
    run_id = _data(runner_client.post(f'{SCHEDULES}/{task_id}/trigger', headers=headers))['uuid']
    run = _terminal_run(runner_client, headers, task_id, run_id)
    assert run['status'] == 'completed', (
        f'status={run.get("status")} reason={run.get("status_reason")} '
        f'code={run.get("error_code")} error={run.get("error_message")}'
    )
    assert run['result_summary'] == f'pong:{task_id}:{run_id}'


@pytest.mark.skipif(not os.environ.get('LANGBOT_CLI_BIN'), reason='Set LANGBOT_CLI_BIN to a compiled lbctl')
def test_lbctl_schedule_lifecycle(mcp_http_client, mcp_credentials, owner, tmp_path, message_delivery):
    message, receiver = message_delivery
    config = tmp_path / 'lbctl.yaml'
    env = {key: value for key, value in os.environ.items() if not key.startswith('LANGBOT_')}
    env['SCHEDULE_TEST_KEY'] = mcp_credentials['owner_key']

    def cli(*args, payload=None):
        result = subprocess.run(
            [os.environ['LANGBOT_CLI_BIN'], '--config', str(config), '-o', 'json', *args],
            env=env,
            input=json.dumps(payload) if payload is not None else None,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        envelope = json.loads(result.stdout)
        assert envelope['ok'] is True, envelope
        return envelope['data']

    cli(
        'context',
        'add',
        'e2e',
        '--endpoint',
        str(mcp_http_client.base_url),
        '--api-key-env',
        'SCHEDULE_TEST_KEY',
        '--expect-workspace',
        mcp_credentials['workspace_uuid'],
    )
    cli('context', 'use', 'e2e')

    def schedule(*args, payload=None):
        if payload is not None:
            args = (*args, '--file', '-')
        return cli('schedule', *args, payload=payload)

    _assert_preview(schedule('preview', payload={'schedule_data': INTERVAL, 'count': 2}))
    task_id = schedule(
        'create', '--yes', payload={'schedule_data': {**INTERVAL, 'name': 'cli', 'action_spec': message}}
    )['uuid']
    assert _tasks(mcp_http_client, owner)[task_id]['name'] == 'cli'
    assert task_id in {row['uuid'] for row in schedule('list')}
    assert schedule('get', task_id)['uuid'] == task_id
    for action, status in [('pause', 'paused'), ('resume', 'active')]:
        assert schedule(action, task_id, '--yes')['status'] == status
        assert _tasks(mcp_http_client, owner)[task_id]['status'] == status
    run_id = schedule('trigger', task_id, '--yes')['uuid']
    run = _terminal_run(mcp_http_client, owner, task_id, run_id)
    _assert_delivered(receiver, run)
    [reported] = schedule('runs', task_id)
    assert (reported['uuid'], reported['status']) == (run_id, run['status'])
    assert schedule('archive', task_id, '--yes')['status'] == 'archived'
    assert _tasks(mcp_http_client, owner, include_archived='true')[task_id]['status'] == 'archived'
    assert schedule('delete', task_id, '--yes') is True
    assert task_id not in _tasks(mcp_http_client, owner, include_archived='true')
