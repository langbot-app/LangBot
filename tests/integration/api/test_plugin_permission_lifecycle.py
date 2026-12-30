"""Opt-in real HTTP/Core/Runtime/SDK lifecycle on a disposable local instance.

LANGBOT_PERMISSION_E2E=1 .venv/bin/python -m pytest -q -s \
    tests/integration/api/test_plugin_permission_lifecycle.py
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import base64
from importlib.metadata import version
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import zipfile

import httpx
import pytest
import yaml

from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tools.base.env import stop_owned_process


pytestmark = [
    pytest.mark.p0_permissions,
    pytest.mark.skipif(os.environ.get('LANGBOT_PERMISSION_E2E') != '1', reason='Opt-in local instance E2E'),
]
ROOT = Path(__file__).resolve().parents[3]


def free_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def package(path, name, version, operations, *, runner=False, gate=False):
    manifest = {
        'apiVersion': 'langbot/v1',
        'kind': 'Plugin',
        'metadata': {
            'author': 'permissionse2e',
            'name': name,
            'version': version,
            'label': {'en_US': 'Permission E2E'},
            'description': {'en_US': 'Local-only permission probe'},
            'icon': 'assets/icon.svg',
        },
        'spec': {
            'version': version,
            'config': [],
            'components': {
                'Page': {'fromDirs': [{'path': 'components/pages/'}]},
                'EventListener': {'fromDirs': [{'path': 'components/listeners/'}]},
            },
        },
        'execution': {'python': {'path': 'main.py', 'attr': 'ProbePlugin'}},
    }
    if operations is not None:
        manifest['spec']['permissions'] = {'workspace_operations': operations, 'capabilities': []}
    page = {
        'apiVersion': 'langbot/v1',
        'kind': 'Page',
        'metadata': {'name': 'probe', 'label': {'en_US': 'Probe'}},
        'spec': {'path': 'probe.html'},
        'execution': {'python': {'path': 'probe.py', 'attr': 'ProbePage'}},
    }
    sources = {
        'manifest.yaml': yaml.safe_dump(manifest),
        'main.py': 'from langbot_plugin.api.definition.plugin import BasePlugin\nclass ProbePlugin(BasePlugin):\n    pass\n',
        'components/pages/probe.yaml': yaml.safe_dump(page),
        'components/pages/probe.html': '<!doctype html><title>Permission probe</title>',
        'components/listeners/probe.yaml': yaml.safe_dump(
            {
                'apiVersion': 'langbot/v1',
                'kind': 'EventListener',
                'metadata': {'name': 'permission_probe', 'label': {'en_US': 'Permission probe'}},
                'spec': {},
                'execution': {'python': {'path': 'probe.py', 'attr': 'PermissionProbe'}},
            }
        ),
        'components/listeners/probe.py': (
            'from langbot_plugin.api.definition.components.common.event_listener import EventListener\n'
            'class PermissionProbe(EventListener):\n'
            '    async def initialize(self):\n'
            '        self.plugin.permission_probe = self\n'
            '    async def probe(self, operation, arguments):\n'
            '        return await self.plugin.workspace.call(operation, **arguments)\n'
        ),
        'components/pages/probe.py': (
            'from langbot_plugin.api.definition.components.page import Page, PageResponse\n'
            'class ProbePage(Page):\n'
            '    async def handle_api(self, request):\n'
            '        operation = (request.body or {}).get("operation", "stats.basic")\n'
            '        arguments = (request.body or {}).get("arguments", {})\n'
            '        result = await self.plugin.permission_probe.probe(operation, arguments)\n'
            '        return PageResponse.ok(result)\n'
        ),
        'assets/icon.svg': '<svg xmlns="http://www.w3.org/2000/svg"/>',
        'README.md': 'Local permission lifecycle probe. No providers or dependencies.\n',
    }
    if runner:
        manifest['spec']['components']['Runner'] = {'fromDirs': [{'path': 'components/runner/'}]}
        sources['manifest.yaml'] = yaml.safe_dump(manifest)
        component = yaml.safe_load(
            (ROOT / 'sdk/examples/workspace_runner_plugin/components/runner/default.yaml').read_text()
        )
        component['execution']['python']['attr'] = 'ProbeRunner'
        sources['components/runner/default.yaml'] = yaml.safe_dump(component)
        sources['components/runner/default.py'] = (
            'from langbot_plugin.api.definition.components.runner.runner import Runner\n'
            'from langbot_plugin.api.entities.builtin.runner.result import RunnerResult\n'
            'from langbot_plugin.api.entities.builtin.provider.message import Message\n'
            'class ProbeRunner(Runner):\n'
            '    async def run(self, ctx):\n'
            '        yield RunnerResult.run_completed(ctx.run_id, Message(role="assistant", content="OPERATIONS_OK"))\n'
        )
    if gate:
        sources['components/pages/probe.py'] = (
            'from langbot_plugin.api.definition.components.page import Page, PageResponse\n'
            'class ProbePage(Page):\n'
            '    async def handle_api(self, request):\n'
            '        if request.endpoint == "/release":\n'
            '            self.plugin.gate.set()\n'
            '        return PageResponse.ok({"started": getattr(self.plugin, "started", False)})\n'
        )
        sources['components/runner/default.py'] = (
            'import asyncio, json\n'
            'from langbot_plugin.api.definition.components.runner.runner import Runner\n'
            'from langbot_plugin.api.entities.builtin.runner.result import RunnerResult\n'
            'from langbot_plugin.api.entities.builtin.provider.message import Message\n'
            'class ProbeRunner(Runner):\n'
            '    async def run(self, ctx):\n'
            '        self.plugin.gate = asyncio.Event()\n'
            '        self.plugin.started = True\n'
            '        await self.plugin.gate.wait()\n'
            '        result = await ctx.api.workspace.call("stats.basic")\n'
            '        self.plugin.started = False\n'
            '        yield RunnerResult.run_completed(ctx.run_id, Message(role="assistant", content=json.dumps(result)))\n'
        )
    with zipfile.ZipFile(path, 'w') as archive:
        for filename, content in sources.items():
            archive.writestr(filename, content)


class Instance:
    def __init__(self, directory, client):
        self.directory = directory
        self.client = client
        self.member = {}
        self.api_key = {}
        self.events = []

    def request(self, label, method, endpoint, *, identity='member', record=True, **kwargs):
        headers = self.api_key if identity == 'api_key' else self.member
        response = self.client.request(method, endpoint, headers=headers, **kwargs)
        if record:
            try:
                body = response.json()
            except ValueError:
                body = response.text[:2000]
            self.events.append(
                {
                    'action': label,
                    'method': method,
                    'endpoint': endpoint,
                    'identity': identity,
                    'http_status': response.status_code,
                    'body': body,
                }
            )
            (self.directory / 'http-actions.json').write_text(json.dumps(self.events, indent=2), encoding='utf-8')
        return response

    def install(self, name, version, operations, *, runner=False, gate=False):
        archive = self.directory / f'{name}-{version}.zip'
        package(archive, name, version, operations, runner=runner, gate=gate)
        with archive.open('rb') as source:
            response = self.request(
                f'install {name} {version}',
                'POST',
                '/api/v1/plugins/install/local',
                files={'file': (archive.name, source, 'application/zip')},
            )
        assert response.status_code == 200, response.text
        task_id = response.json()['data']['task_id']
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            task_response = self.request('poll installation', 'GET', f'/api/v1/system/tasks/{task_id}', record=False)
            task = task_response.json()['data']
            if task['runtime']['done']:
                self.request(f'installation finished {name} {version}', 'GET', f'/api/v1/system/tasks/{task_id}')
                assert task['runtime']['exception'] is None, task
                metadata = json.loads((self.directory / 'instance-metadata.json').read_text())
                ports = set(metadata['ports'])
                listeners = subprocess.check_output(['ss', '-ltnH'], text=True).splitlines()
                owned = [row for row in listeners if int(row.split()[3].rsplit(':', 1)[1]) in ports]
                (self.directory / 'live-listeners.txt').write_text('\n'.join(owned) + '\n', encoding='utf-8')
                assert owned and all(row.split()[3].startswith(('127.0.0.1:', '[::1]:')) for row in owned)
                return
            time.sleep(0.3)
        pytest.fail(f'Installation task {task_id} timed out')

    def permissions(self, name):
        response = self.request(f'permissions {name}', 'GET', f'/api/v1/plugins/permissionse2e/{name}/permissions')
        assert response.status_code == 200, response.text
        return response.json()['data']

    def change(self, name, operations, *, confirm=False, capabilities=None, identity='member'):
        return self.request(
            f'permissions update {name} confirm={confirm}',
            'PUT',
            f'/api/v1/plugins/permissionse2e/{name}/permissions',
            identity=identity,
            json={'workspace_operations': operations, 'capabilities': capabilities or [], 'confirm': confirm},
        )

    def call(self, name, operation='stats.basic', *, wait_ready=False, **arguments):
        deadline = time.monotonic() + (45 if wait_ready else 0)
        while True:
            response = self.request(
                f'SDK call {name} {operation}',
                'POST',
                f'/api/v1/plugins/permissionse2e/{name}/page-api',
                json={
                    'page_id': 'probe',
                    'endpoint': '/probe',
                    'method': 'POST',
                    'body': {'operation': operation, 'arguments': arguments},
                },
            )
            if response.status_code != 400 or response.json().get('msg') != 'Plugin not found':
                return response
            if time.monotonic() >= deadline:
                return response
            time.sleep(0.5)


@pytest.fixture(scope='module')
def instance(request):
    evidence = ROOT / '.qa' / 'permissions'
    evidence.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='permissions-e2e-', dir=evidence))
    os.chmod(directory, 0o700)
    private = directory / 'instance'
    private.mkdir()
    ports = [free_port() for _ in range(3)]
    assert len(set(ports)) == 3 and not set(ports) & {3370, 3380}
    config_path = create_minimal_config(private, ports[0])
    create_test_directories(private)
    config = yaml.safe_load(config_path.read_text())
    config['api']['host'] = '127.0.0.1'
    if getattr(request, 'param', None) in ('team-memory', 'team-memory-pc'):
        config['box'].update(enabled=True, backend='docker')
        config['box']['local'].update(profile='offline', image='python:3.12-alpine')
    if getattr(request, 'param', None) in ('tombstone', 'recent-monitoring'):
        config['plugin']['tombstone'] = {'enabled': True, 'dry_run': False}
    config['system']['jwt']['secret'] = secrets.token_urlsafe(32)
    config['plugin'].update(
        enable=True,
        enable_marketplace=False,
        runtime_ws_url=f'ws://127.0.0.1:{ports[1]}/control/ws',
        display_plugin_debug_url=f'ws://127.0.0.1:{ports[2]}/plugin/debug/ws',
    )
    adapters = ROOT / 'src/langbot/pkg/platform/sources'
    config['system']['disabled_adapters'] = [
        yaml.safe_load(path.read_text())['metadata']['name']
        for path in adapters.glob('*.yaml')
        if path.stem != 'websocket'
    ]
    config_path.write_text(yaml.safe_dump(config), encoding='utf-8')
    os.chmod(config_path, 0o600)
    environment = {key: value for key, value in os.environ.items() if key in {'PATH', 'LANG', 'LC_ALL', 'VIRTUAL_ENV'}}
    home = private / 'home'
    home.mkdir()
    temporary = private / 'tmp'
    temporary.mkdir()
    environment.update(
        PYTHONPATH=os.pathsep.join([str(ROOT / 'tests/fixtures/permissions_network'), str(ROOT / 'src')]),
        PYTHONUTF8='1',
        PYTHONIOENCODING='utf-8',
        SPACE__DISABLE_TELEMETRY='true',
        SPACE__DISABLE_MODELS_SERVICE='true',
        ANONYMIZED_TELEMETRY='False',
        NO_PROXY='127.0.0.1,localhost',
        UV_OFFLINE='1',
        PIP_NO_INDEX='1',
        HOME=str(home),
        TMPDIR=str(temporary),
        XDG_CONFIG_HOME=str(home / '.config'),
        XDG_CACHE_HOME=str(home / '.cache'),
        PYTHONNOUSERSITE='1',
    )
    command = [sys.executable, '-m', 'langbot']
    team_probe = getattr(request, 'param', None) in ('agent-team', 'team-memory', 'team-memory-pc')
    if getattr(request, 'param', None) in ('tombstone', 'recent-monitoring'):
        command = [sys.executable, str(ROOT / 'tests/fixtures/tombstone_instance.py')]
    elif team_probe:
        # This plugin declares scheduling permissions from the coordinated SDK checkout.
        environment['PYTHONPATH'] += os.pathsep + str(ROOT / 'sdk/src')
        if request.param == 'agent-team':
            command = [sys.executable, str(ROOT / 'tests/manual/fixtures/agent_team_instance.py')]
    metadata = {
        'command': command,
        'ports': ports,
        'root_revision': os.environ.get('GITHUB_SHA')
        or subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'sdk': f'langbot-plugin {version("langbot-plugin")}',
        'network': 'loopback-only socket guard; stdio Core/Runtime control; no application mocks',
    }
    metadata['schema_setup'] = 'Normal fresh-instance startup, no precreated database'
    process = None
    expected_logs = []
    try:
        with (directory / 'core.stdout.log').open('wb') as stdout, (directory / 'core.stderr.log').open('wb') as stderr:
            process = subprocess.Popen(
                command, cwd=private, env=environment, stdout=stdout, stderr=stderr, start_new_session=True
            )
            metadata['pid'] = process.pid
            (directory / 'instance-metadata.json').write_text(json.dumps(metadata, indent=2))
            print(f'PERMISSION_E2E_ARTIFACTS={directory}', flush=True)
            with httpx.Client(base_url=f'http://127.0.0.1:{ports[0]}', timeout=120, trust_env=False) as client:
                deadline = time.monotonic() + int(os.environ.get('LANGBOT_PERMISSION_STARTUP_TIMEOUT', '180'))
                while time.monotonic() < deadline:
                    assert process.poll() is None, f'Core exited; inspect {directory.name} logs'
                    try:
                        if client.get('/api/v1/system/info', timeout=2).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.5)
                else:
                    pytest.fail('Core startup timed out')
                running = Instance(directory, client)
                credentials = {'user': 'permissions@langbot.test', 'password': secrets.token_urlsafe(24)}
                initialized = client.post('/api/v1/user/init', json=credentials)
                assert initialized.status_code == 200 and initialized.json()['code'] == 0
                authenticated = client.post('/api/v1/user/auth', json=credentials)
                assert authenticated.status_code == 200 and authenticated.json()['code'] == 0
                running.member = {'Authorization': f'Bearer {authenticated.json()["data"]["token"]}'}
                key_response = running.request(
                    'create isolated API key',
                    'POST',
                    '/api/v1/apikeys',
                    json={'name': 'Permission E2E only'},
                    record=False,
                )
                assert key_response.status_code == 200, key_response.text
                running.api_key = {'Authorization': f'Bearer {key_response.json()["data"]["key"]["key"]}'}
                deadline = time.monotonic() + 60
                polling_started = datetime.now(timezone.utc)
                unavailable = 0
                while time.monotonic() < deadline:
                    # The HTTP server starts before the separate Runtime. Confirm
                    # the connection milestone before probing the live status.
                    if not team_probe and b'plugin_runtime_ready' not in (directory / 'core.stdout.log').read_bytes():
                        assert process.poll() is None, f'Core exited; inspect {directory.name} logs'
                        time.sleep(0.1)
                        continue
                    readiness = client.get('/api/v1/system/status/plugin-system', headers=running.member)
                    if team_probe and readiness.status_code == 503:
                        unavailable += 1
                    if readiness.status_code == 200 and readiness.json()['data']['is_connected']:
                        break
                    time.sleep(0.3)
                else:
                    pytest.fail('Plugin Runtime startup timed out')
                if unavailable:
                    # Count client-observed readiness responses only. Leave all business requests under log_scan.
                    expected_logs.append(
                        {
                            'case': request.param,
                            'pattern': 'core|CORE.HTTP|access||GET /api/v1/system/status/plugin-system 5xx',
                            'reason': 'The Runtime returned 503 while starting, then reported connected.',
                            'max_count': unavailable,
                            'not_before': polling_started.isoformat(),
                            'not_after': datetime.now(timezone.utc).isoformat(),
                        }
                    )
                yield running
    finally:
        if process is not None:
            graceful = stop_owned_process(process, timeout=15, group_grace=5)
            metadata['exit_code'] = process.poll()
            metadata['stopped'] = process.poll() is not None
            members = subprocess.check_output(['ps', '-eo', 'pid,pgid,stat'], text=True).splitlines()[1:]
            metadata['remaining_live_processes'] = [
                row.strip()
                for row in members
                if row.split()[1] == str(process.pid) and not row.split()[2].startswith('Z')
            ]
            (directory / 'instance-metadata.json').write_text(json.dumps(metadata, indent=2))
            assert not metadata['remaining_live_processes'], 'Owned process group did not stop'
            if team_probe:
                (directory / 'expected-log-anomalies.json').write_text(json.dumps(expected_logs), encoding='utf-8')
                assert graceful and process.returncode == 0, 'Team Core did not exit cleanly'


@pytest.mark.contract('permission_lifecycle')
def test_oss_plugin_tombstone_policy_is_absent(instance):
    response = instance.request('read idle plugin policy', 'GET', '/api/v1/plugins/tombstone')
    assert response.status_code == 200
    assert response.json() == {'code': 0, 'msg': 'ok', 'data': {'policy': None, 'notice_at': None}}


@pytest.mark.contract('permission_lifecycle')
@pytest.mark.parametrize(('instance', 'days'), [('tombstone', 4), ('recent-monitoring', 1)], indirect=['instance'])
def test_oss_tombstone_policy_without_subscription(instance, days):
    response = instance.request('read manually enabled policy', 'GET', '/api/v1/plugins/tombstone')
    assert response.status_code == 200
    policy = response.json()['data']['policy']
    assert policy['idle_tombstone_days'] == 3 and policy['upgrade_url'] is None
    name = 'idle-probe'
    instance.install(name, '0.1.0', ['stats.basic'])
    assert instance.change(name, ['stats.basic'], confirm=True).status_code == 200
    assert instance.call(name, wait_ready=True).json()['data']['ok']
    private = instance.directory / 'instance'
    (private / 'age-fixture').write_text(str(days))
    deadline = time.monotonic() + 60
    while not (private / 'scan-count').exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert int((private / 'scan-count').read_text()) == int(days >= 3)
    if days < 3:
        assert instance.call(name, wait_ready=True).json()['data']['ok']
        return
    response = instance.request('restore idle plugin', 'POST', f'/api/v1/plugins/permissionse2e/{name}/restore')
    task_id = response.json()['data']['task_id']
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        task = instance.request(
            'poll restore', 'GET', f'/api/v1/system/tasks/{task_id}', identity='api_key', record=False
        ).json()['data']
        if task['status'] in {'succeeded', 'failed', 'cancelled'}:
            assert task['status'] == 'succeeded', task
            break
        time.sleep(0.3)
    else:
        pytest.fail('Restore timed out')
    assert instance.call(name, wait_ready=True).json()['data']['ok']


@pytest.mark.contract('permission_lifecycle')
def test_real_permission_lifecycle(instance):
    contract_errors = []
    instance.install('strict-probe', '0.1.0', ['stats.basic'])
    state = instance.permissions('strict-probe')
    assert state['pending_confirmation'] and not state['enabled']
    assert state['grants']['workspace_operations'] == []
    denied = instance.change('strict-probe', ['stats.basic'], identity='api_key')
    assert denied.status_code == 403 and denied.json()['code'] == 'permission_denied', denied.text
    refused = instance.call('strict-probe')
    assert refused.status_code != 200 or not refused.json().get('data', {}).get('ok'), refused.text
    confirmed = instance.change('strict-probe', ['stats.basic'], confirm=True, identity='api_key')
    assert confirmed.status_code == 200, confirmed.text
    state = instance.permissions('strict-probe')
    assert state['enabled'] and not state['pending_confirmation']
    called = instance.call('strict-probe', wait_ready=True)
    assert called.status_code == 200 and called.json()['data']['ok'] is True, called.text
    revoked = instance.change('strict-probe', [])
    assert revoked.status_code == 200, revoked.text
    denied = instance.call('strict-probe')
    assert denied.status_code == 200 and denied.json()['data']['ok'] is False, denied.text
    if denied.json()['data']['error']['code'] != 'permission_denied':
        contract_errors.append({'stage': 'revoke', 'response': denied.json()})
    assert instance.change('strict-probe', ['stats.basic'], confirm=True).status_code == 200
    instance.install('strict-probe', '0.2.0', ['stats.basic', 'pipeline.list'])
    state = instance.permissions('strict-probe')
    assert state['enabled'] and state['pending_confirmation']
    assert state['grants']['workspace_operations'] == ['stats.basic']
    old_call = instance.call('strict-probe', wait_ready=True)
    assert old_call.status_code == 200 and old_call.json()['data']['ok'] is True, old_call.text
    new_call = instance.call('strict-probe', 'pipeline.list')
    assert new_call.status_code == 200 and new_call.json()['data']['ok'] is False, new_call.text
    confirmed = instance.change('strict-probe', ['stats.basic', 'pipeline.list'], confirm=True)
    assert confirmed.status_code == 200, confirmed.text
    assert not instance.permissions('strict-probe')['pending_confirmation']
    new_call = instance.call('strict-probe', 'pipeline.list')
    assert new_call.status_code == 200 and new_call.json()['data']['ok'] is True, new_call.text
    assert not contract_errors, contract_errors


@pytest.mark.contract('permission_legacy')
def test_real_legacy_confirmation_and_application_denial(instance):
    instance.install('legacy-probe', '0.1.0', None)
    state = instance.permissions('legacy-probe')
    assert state['compatibility_mode'] and state['pending_confirmation'] and not state['enabled']
    refused = instance.call('legacy-probe')
    assert refused.status_code != 200 or not refused.json().get('data', {}).get('ok'), refused.text
    invalid = instance.change('legacy-probe', [], confirm=True)
    assert invalid.status_code == 400, invalid.text
    capabilities = [row['id'] for row in state['permissions'] if row['category'] == 'capabilities']
    confirmed = instance.change('legacy-probe', [], capabilities=capabilities, confirm=True, identity='api_key')
    assert confirmed.status_code == 200, confirmed.text
    state = instance.permissions('legacy-probe')
    assert state['enabled'] and state['compatibility_mode'] and not state['pending_confirmation']
    denied = instance.call('legacy-probe', wait_ready=True)
    assert denied.status_code == 200 and denied.json()['data']['ok'] is False, denied.text
    assert denied.json()['data']['error']['code'] == 'permission_denied', denied.text


@pytest.mark.contract('permission_transport')
def test_operation_audit_ownership_over_http(instance):
    """Read the persisted audit stream through the same public API as the caller."""

    def call(operation, body, request_id, *, identity='member'):
        auth = instance.member if identity == 'member' else instance.api_key
        return instance.client.post(
            f'/api/v1/operations/{operation}', headers={**auth, 'X-Request-Id': request_id}, json=body
        )

    settings = 'settings.governance.update'
    before = call('settings.governance.get', {}, 'audit-before').json()['data']
    policy = {'level': 2 if before['configured_level'] == 1 else 1, 'dedupe_window_seconds': 0}
    requests = {'audit-change', 'audit-noop', 'audit-denial'}
    try:
        assert call(settings, policy, 'audit-change').status_code == 200
        assert call(settings, policy, 'audit-noop').status_code == 200
        denied = call('workspace.member.remove', {'account_uuid': 'missing'}, 'audit-denial', identity='api_key')
        assert denied.status_code == 401 and denied.json()['code'] == 'invalid_authentication'

        # The denial follows both updates in the writer queue.
        deadline = time.monotonic() + 10
        while True:
            listing = call('settings.operation_logs.list', {}, 'audit-list')
            assert listing.status_code == 200
            rows = [row for row in listing.json()['data']['records'] if row['request_id'] in requests]
            if any(row['route'] == 'workspace.member.remove' for row in rows):
                break
            assert time.monotonic() < deadline, 'No permission denial in the audit stream'
            time.sleep(0.1)
        changes = [row for row in rows if row['action'] == 'settings_update']
        assert [(row['request_id'], row['outcome']) for row in changes] == [('audit-change', 'ok')]
        assert not any(row['route'] == settings for row in rows)
        denials = [row for row in rows if row['route'] == 'workspace.member.remove']
        assert [(row['request_id'], row['outcome']) for row in denials] == [('audit-denial', 'denied')]
    finally:
        restore = {'level': before['configured_level'], 'dedupe_window_seconds': before['dedupe_window_seconds']}
        assert call(settings, restore, 'audit-restore').status_code == 200


@pytest.mark.contract('permission_transport')
def test_real_operations_transport(instance):
    catalog = instance.request('operation catalog', 'GET', '/api/v1/operations', identity='api_key')
    assert catalog.status_code == 200, catalog.text
    operations = catalog.json()['operations']
    print(f'API_KEY_OPERATION_COUNT={len(operations)}', flush=True)
    assert 'agent.list' in {operation['id'] for operation in operations}
    listed = instance.request('agent.list', 'POST', '/api/v1/operations/agent.list', identity='api_key', json={})
    assert listed.status_code == 200 and listed.json()['code'] == 0, listed.text
    png = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aG1sAAAAASUVORK5CYII='
    )
    uploaded = instance.request(
        'upload operation image',
        'POST',
        '/api/v1/files/images',
        identity='api_key',
        files={'file': ('pixel.png', png, 'image/png')},
    )
    assert uploaded.status_code == 200, uploaded.text
    downloaded = instance.request(
        'file.image.get',
        'POST',
        '/api/v1/operations/file.image.get',
        identity='api_key',
        json={'file_key': uploaded.json()['data']['file_key']},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.json()['data']['media_type'] == 'image/png'
    assert base64.b64decode(downloaded.json()['data']['content'], validate=True) == png
    archive = instance.directory / 'operations-probe.lbpkg'
    package(archive, 'operations-probe', '0.1.0', [], runner=True)
    with archive.open('rb') as source:
        installed = instance.request(
            'install operations probe',
            'POST',
            '/api/v1/plugins/install/local',
            identity='api_key',
            files={'file': (archive.name, source, 'application/zip')},
        )
    assert installed.status_code == 200, installed.text
    task_id = installed.json()['data']['task_id']
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        task = instance.request(
            'installation status', 'GET', f'/api/v1/system/tasks/{task_id}', identity='api_key', record=False
        ).json()['data']
        if task['status'] != 'running':
            assert task['status'] == 'succeeded', task
            break
        time.sleep(0.3)
    else:
        pytest.fail('Probe installation timed out')
    payload = {'author': 'permissionse2e', 'plugin_name': 'operations-probe'}
    before = instance.request(
        'pending permissions', 'POST', '/api/v1/operations/plugin.permissions.get', identity='api_key', json=payload
    )
    assert before.json()['data']['pending_confirmation'] and not before.json()['data']['enabled']
    confirmed = instance.request(
        'confirm via API key',
        'POST',
        '/api/v1/operations/plugin.permissions.update',
        identity='api_key',
        json={**payload, 'confirm': True},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()['data']['enabled'] and not confirmed.json()['data']['pending_confirmation']
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        metadata = instance.request(
            'agent metadata', 'POST', '/api/v1/operations/agent.metadata', identity='api_key', json={}, record=False
        )
        runners = metadata.json()['data']['event_processors']
        matching = [runner for runner in runners if 'operations-probe' in json.dumps(runner)]
        if matching:
            break
        time.sleep(0.3)
    assert matching, metadata.text
    runner_id = matching[0]['id']
    created = instance.request(
        'create debug agent',
        'POST',
        '/api/v1/operations/agent.create',
        identity='api_key',
        json={
            'agent_data': {
                'name': 'Operations probe',
                'config': {
                    'runner': {'id': runner_id},
                    'runner_config': {runner_id: {}},
                },
            }
        },
    )
    assert created.status_code == 200, created.text
    agent_uuid = created.json()['data']['uuid']
    streamed = instance.request(
        'agent.debug.stream',
        'POST',
        '/api/v1/operations/agent.debug.stream/stream',
        identity='api_key',
        json={'agent_uuid': agent_uuid, 'payload': {'text': 'hello'}},
    )
    assert streamed.status_code == 200, streamed.text
    assert 'OPERATIONS_OK' in streamed.text and 'event: done\n' in streamed.text, streamed.text
    assert 'event: error' not in streamed.text
    failed = instance.request(
        'stream error',
        'POST',
        '/api/v1/operations/agent.debug.stream/stream',
        identity='api_key',
        json={'agent_uuid': 'missing', 'payload': {}},
    )
    assert failed.status_code == 200 and 'event: error\n' in failed.text, failed.text
    assert 'event: done' not in failed.text


@pytest.mark.contract('permission_transport')
def test_installed_plugin_delegation_is_private_and_does_not_create_schedules(instance):
    """A Page delegates to another installation's Runner with no scheduler or Box grants."""
    sender, peer = 'delegator', 'delegation-runner'
    grants = ['agent.list', 'agent.delegation.submit', 'agent.delegation.receipt']
    for name in (sender, peer):
        instance.install(name, '0.1.0', grants, runner=name == peer)
        assert instance.change(name, grants, confirm=True).status_code == 200
        assert instance.call(name, 'agent.list', wait_ready=True).json()['data']['ok']

    deadline = time.monotonic() + 45
    while True:
        metadata = instance.request(
            'runner metadata', 'POST', '/api/v1/operations/agent.metadata', json={}, record=False
        )
        runners = metadata.json()['data']['event_processors']
        runner = next((row['id'] for row in runners if peer in row['id']), None)
        if runner:
            break
        assert time.monotonic() < deadline, metadata.text
        time.sleep(0.2)
    config = {'runner': {'id': runner}, 'runner_config': {runner: {}}}
    created = instance.request(
        'create delegation target',
        'POST',
        '/api/v1/operations/agent.create',
        json={'agent_data': {'name': 'Delegation target', 'config': config}},
    )
    agent = created.json()['data']['uuid']
    action = {'type': 'agent', 'agent_uuid': agent, 'prompt_template': 'Confirm receipt'}

    def call(plugin, operation, **arguments):
        response = instance.call(plugin, 'agent.delegation.' + operation, request_id='attempt-1', **arguments)
        assert response.status_code == 200, response.text
        return response.json()['data']

    accepted = call(sender, 'submit', action_spec=action)
    assert accepted['ok'], accepted
    run = accepted['result']['run_id']
    assert call(sender, 'submit', action_spec=action)['result']['run_id'] == run
    deadline = time.monotonic() + 45
    while True:
        receipt = call(sender, 'receipt')['result']
        assert receipt['run_id'] == run
        if receipt['status'] not in ('queued', 'claimed', 'running'):
            break
        assert time.monotonic() < deadline, receipt
        time.sleep(0.2)
    assert receipt['status'] == 'completed' and receipt['result_summary'] == 'OPERATIONS_OK', receipt
    assert call(peer, 'receipt')['error']['code'] == 'resource_not_found'
    assert instance.change(sender, ['agent.list']).status_code == 200
    assert call(sender, 'receipt')['error']['code'] == 'permission_denied'
    assert call(sender, 'submit', action_spec=action)['error']['code'] == 'permission_denied'
    history = instance.request('public runs', 'GET', f'/api/v1/agents/{agent}/runs')
    assert history.json()['data']['items'] == []
    schedules = instance.request('all schedules', 'GET', '/api/v1/schedules', params={'include_archived': 'true'})
    assert schedules.json()['data']['schedules'] == []


@pytest.mark.contract('permission_inflight')
def test_revocation_is_rechecked_after_run_admission(instance):
    instance.install('gated-probe', '0.1.0', ['stats.basic'], runner=True, gate=True)
    assert instance.change('gated-probe', ['stats.basic'], confirm=True).status_code == 200
    deadline = time.monotonic() + 45
    while True:
        metadata = instance.request(
            'runner metadata', 'POST', '/api/v1/operations/agent.metadata', json={}, record=False
        )
        matching = [row for row in metadata.json()['data']['event_processors'] if 'gated-probe' in json.dumps(row)]
        if matching:
            break
        assert time.monotonic() < deadline, metadata.text
        time.sleep(0.2)
    runner_id = matching[0]['id']
    created = instance.request(
        'create gated agent',
        'POST',
        '/api/v1/operations/agent.create',
        json={
            'agent_data': {
                'name': 'Revocation probe',
                'config': {'runner': {'id': runner_id}, 'runner_config': {runner_id: {}}},
            },
        },
    )
    assert created.status_code == 200, created.text
    agent_uuid = created.json()['data']['uuid']

    def page(endpoint):
        response = instance.client.post(
            '/api/v1/plugins/permissionse2e/gated-probe/page-api',
            headers=instance.member,
            json={
                'page_id': 'probe',
                'endpoint': endpoint,
                'method': 'POST',
                'body': {},
            },
        )
        assert response.status_code == 200, response.text
        return response.json()['data']

    def turn():
        return instance.client.post(
            '/api/v1/operations/agent.debug.stream/stream',
            headers=instance.member,
            json={'agent_uuid': agent_uuid, 'payload': {'text': 'permission probe'}},
        )

    def admitted_turn(*, revoke):
        with ThreadPoolExecutor(max_workers=1) as executor:
            response = executor.submit(turn)
            try:
                deadline = time.monotonic() + 30
                while not page('/status')['started']:
                    assert time.monotonic() < deadline, 'Runner did not reach the controlled admission boundary'
                    time.sleep(0.1)
                if revoke:
                    assert instance.change('gated-probe', []).status_code == 200
            finally:
                page('/release')
            completed = response.result(timeout=30)
        assert completed.status_code == 200, completed.text
        frames = [json.loads(line[6:]) for line in completed.text.splitlines() if line.startswith('data: ')]
        finished = [frame for frame in frames if frame.get('kind') == 'completed']
        assert len(finished) == 1, completed.text
        return json.loads(finished[0]['data']['final_text'])

    assert admitted_turn(revoke=False)['ok'] is True
    denied = admitted_turn(revoke=True)
    assert denied['ok'] is False and denied['error'], denied
    # Reconfirmation is required; the previous run must not restore the revoked grant.
    assert instance.permissions('gated-probe')['grants']['workspace_operations'] == []
    assert instance.change('gated-probe', ['stats.basic'], confirm=True).status_code == 200
    assert admitted_turn(revoke=False)['ok'] is True


@pytest.mark.contract('permission_key_revocation')
def test_api_key_scopes_and_revocation_apply_to_http_and_mcp(instance):
    created = instance.request(
        'create read-only key',
        'POST',
        '/api/v1/apikeys',
        record=False,
        json={'name': 'Read-only transport probe', 'scopes': ['resource.view']},
    )
    assert created.status_code == 200, created.text
    key = created.json()['data']['key']
    headers = {'Authorization': 'Bearer ' + key['key']}
    mcp_headers = {**headers, 'Accept': 'application/json, text/event-stream'}
    get = instance.client.get('/api/v1/pipelines', headers=headers)
    assert get.status_code == 200, get.text
    denied = instance.client.post('/api/v1/operations/pipeline.create', headers=headers, json={'pipeline_data': {}})
    assert denied.status_code == 403, denied.text
    request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'list_pipelines', 'arguments': {}}}
    allowed = instance.client.post('/mcp', headers=mcp_headers, json=request)
    assert allowed.status_code == 200 and not allowed.json()['result'].get('isError'), allowed.text
    request['params'] = {'name': 'create_pipeline', 'arguments': {'pipeline_data': {'name': 'must-not-exist'}}}
    denied = instance.client.post('/mcp', headers=mcp_headers, json=request)
    assert denied.status_code == 200 and denied.json()['result']['isError'], denied.text
    revoked = instance.request('revoke read-only key', 'DELETE', f'/api/v1/apikeys/{key["id"]}', record=False)
    assert revoked.status_code == 200, revoked.text
    assert instance.client.get('/api/v1/pipelines', headers=headers).status_code == 401
    request['params'] = {'name': 'list_pipelines', 'arguments': {}}
    assert instance.client.post('/mcp', headers=mcp_headers, json=request).status_code == 401


@pytest.mark.contract('permission_reinstall')
def test_reinstalled_plugin_does_not_inherit_the_previous_installation_grants(instance):
    instance.install('reinstall-probe', '0.1.0', ['stats.basic'])
    assert instance.change('reinstall-probe', ['stats.basic'], confirm=True).status_code == 200
    previous = instance.permissions('reinstall-probe')
    assert instance.call('reinstall-probe', wait_ready=True).json()['data']['ok'] is True
    removed = instance.request('remove plugin', 'DELETE', '/api/v1/plugins/permissionse2e/reinstall-probe')
    assert removed.status_code == 200, removed.text
    task_id = removed.json()['data']['task_id']
    deadline = time.monotonic() + 60
    while True:
        task = instance.request('removal status', 'GET', f'/api/v1/system/tasks/{task_id}', record=False).json()['data']
        if task['runtime']['done']:
            assert task['runtime']['exception'] is None, task
            break
        assert time.monotonic() < deadline, task
        time.sleep(0.2)
    instance.install('reinstall-probe', '0.1.0', ['stats.basic'])
    current = instance.permissions('reinstall-probe')
    assert current['installation_uuid'] != previous['installation_uuid']
    assert current['pending_confirmation'] and not current['enabled']
    assert current['grants']['workspace_operations'] == []
    denied = instance.call('reinstall-probe')
    assert denied.status_code != 200 or not denied.json().get('data', {}).get('ok'), denied.text
