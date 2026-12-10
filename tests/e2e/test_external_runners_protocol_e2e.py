"""Real HTTP Bot -> Pipeline -> installed Runner -> local vendor protocol."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import yaml

from tests.e2e.test_runner_plugin_runtime import _free_port, _init_and_auth, _install_qa_plugin, _wait_for_qa_runner
from tests.e2e.utils import external_runner_simulators as simulators
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root
from tools.base.env import HOST_RUNTIME, host_environment
from tools.base.http_bot import signed_headers

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.external_runner_protocol,
    pytest.mark.skipif(
        os.environ.get('LANGBOT_EXTERNAL_RUNNER_PROTOCOL_E2E') != '1',
        reason='explicit external runner protocol E2E; set LANGBOT_EXTERNAL_RUNNER_PROTOCOL_E2E=1 with prefetched wheelhouse',
    ),
]

SERVICE_LOGS = ('langbot.stdout.log', 'langbot.stderr.log', 'runtime.log')
FAILURE_HINT = 'Protocol fixture upstream failure'

PLUGINS = {
    'acp': ('acp-agent-runner', 'external.acp_session_id', 'ACP_SIM_OK'),
    'claude': ('claude-code-agent', 'external.claude_code_session_id', 'CLAUDE_SIM_OK'),
    'codex': ('codex-agent', 'external.codex_session_id', 'CODEX_SIM_OK'),
    'dify': ('dify-agent', 'external.conversation_ids', 'DIFY_SIM_OK'),
    'multica': ('multica-agent', 'multica.session_id', 'MULTICA_SIM_OK'),
    'n8n': ('n8n-agent', 'external.session_id', 'N8N_SIM_OK'),
}


@contextlib.contextmanager
def preserve_diagnostics(work, destination, *, cli=None, vendor=None):
    offset = len(vendor.snapshot()) if vendor is not None else 0
    try:
        yield
    finally:
        destination.mkdir(parents=True, exist_ok=True)
        for name in SERVICE_LOGS:
            if (work / name).is_file():
                shutil.copyfile(work / name, destination / name)
        if cli is not None and cli.is_file():
            shutil.copyfile(cli, destination / 'cli.jsonl')
        if vendor is not None:
            (destination / 'vendor.json').write_text(json.dumps(vendor.snapshot()[offset:], indent=2))


@pytest.fixture(scope='session')
def deployment():
    root = find_project_root()
    wheels = Path(os.environ.get('LANGBOT_PLUGIN_WHEELHOUSE', root / '.qa/external-runner-wheels'))
    assert any(wheels.glob('*.whl')), (
        f'Missing prefetched Runner dependency wheels in {wheels}; see daily-endurance.yml'
    )
    ports = set()
    while len(ports) < 3:
        ports.add(_free_port())
    port, control, debug = ports
    with tempfile.TemporaryDirectory(prefix='external-runners-') as directory, contextlib.ExitStack() as stack:
        work = Path(directory)
        diagnostics = (
            Path(os.environ.get('LANGBOT_PROTOCOL_DIAGNOSTICS', root / '.qa/external-runners-protocol/diagnostics'))
            / work.name
        )
        # Registered first so the final copy includes service shutdown and startup failures.
        stack.enter_context(preserve_diagnostics(work, diagnostics / 'deployment'))
        env = host_environment(work, wheels)
        env['SPACE__DISABLE_TELEMETRY'] = 'true'
        create_test_directories(work)
        with patch.dict(os.environ, env, clear=True):
            config_path = create_minimal_config(work, port=port)
        config = yaml.safe_load(config_path.read_text())
        config['api']['host'] = '127.0.0.1'
        config['plugin'].update(
            enable=True, enable_marketplace=False, runtime_ws_url=f'ws://127.0.0.1:{control}/control/ws'
        )
        config['box']['enabled'] = False
        config_path.write_text(yaml.safe_dump(config))
        runtime_log = stack.enter_context((work / 'runtime.log').open('wb'))
        runtime = subprocess.Popen(
            [
                sys.executable,
                '-c',
                HOST_RUNTIME,
                'rt',
                '--ws-control-port',
                str(control),
                '--ws-debug-port',
                str(debug),
            ],
            cwd=work,
            env=env,
            stdout=runtime_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

        def stop_runtime():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(runtime.pid, signal.SIGTERM)
            try:
                runtime.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(runtime.pid, signal.SIGKILL)
                runtime.wait()

        stack.callback(stop_runtime)
        core = LangBotProcess(
            project_root=root,
            work_dir=work,
            port=port,
            timeout=120,
            collect_coverage=False,
            debug=False,
            cli_args=['--standalone-runtime'],
            env_overrides=env,
        )

        def stop_core():
            if core.is_running():
                core.stop()

        stack.callback(stop_core)
        with patch.dict(os.environ, env, clear=True):
            assert core.start(), core.get_logs()
        client = stack.enter_context(httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=90, trust_env=False))
        token = _init_and_auth(client)
        client.headers['Authorization'] = f'Bearer {token}'
        vendor_url, vendor = stack.enter_context(simulators.vendor_server())
        yield root, work, client, token, env, vendor_url, vendor, core, runtime, diagnostics


def runner_config(mode, work, base, log):
    if mode == 'dify':
        return {'base-url': base + '/dify/v1', 'api-key': 'fixture', 'langbot-assets-enabled': False}
    if mode == 'n8n':
        return {'webhook-url': base + '/n8n/webhook', 'langbot-assets-enabled': False}
    if mode == 'multica':
        return {
            'server-url': base + '/multica',
            'api-token': 'fixture',
            'workspace-id': 'fixture',
            'agent': 'Protocol Agent',
            'poll-interval': 0.5,
            'timeout': 15,
            'progress-mode': 'off',
        }
    command = shlex.join([sys.executable, simulators.__file__, mode, str(log)])
    config = {'location': 'local', 'workspace': str(work), 'langbot-assets-enabled': True, 'timeout': 30}
    if mode == 'acp':
        config.update(
            {
                'provider': 'custom',
                'acp-command': command,
                'mcp-bridge-transport': 'http',
                'append-run-scope-prompt': False,
            }
        )
    else:
        config['command'] = command
        if mode == 'codex':
            config['env-json'] = json.dumps({'CODEX_HOME': str(work / 'codex-home')})
    return config


def api(response):
    response.raise_for_status()
    payload = response.json()
    assert payload['code'] == 0, payload
    return payload['data']


def create_route(client, mode, runner, config):
    pipeline = api(client.post('/api/v1/pipelines', json={'name': mode, 'description': ''}))['uuid']
    path = f'/api/v1/pipelines/{pipeline}'
    settings = api(client.get(path))['pipeline']['config']
    settings['ai']['runner'] = {'id': runner, 'expire-time': 0}
    settings['ai']['runner_config'] = {runner: config}
    api(client.put(path, json={'config': settings}))
    bot = api(
        client.post(
            '/api/v1/platform/bots',
            json={
                'name': mode,
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {
                    'signature_required': True,
                    'inbound_secret': 'fixture-signature',
                    'callback_timeout': 3,
                },
                'message_policy': {
                    'output': {'misc': {'exception-handling': 'show-hint', 'failure-hint': FAILURE_HINT}}
                },
                'event_bindings': [
                    {
                        'id': 'protocol',
                        'event_pattern': 'message.received',
                        'target_type': 'pipeline',
                        'target_uuid': pipeline,
                    }
                ],
            },
        )
    )['uuid']
    return bot


def chat(client, bot, text):
    body = json.dumps(
        {'session_type': 'person', 'session_id': 'protocol-session', 'message': [{'type': 'Plain', 'text': text}]}
    ).encode()
    data = api(client.post(f'/bots/{bot}/sync', content=body, headers=signed_headers(body, 'fixture-signature')))
    assert data['session_id'] == 'protocol-session' and data['reply_to'], data
    reply = ''.join(part['text'] for part in data['message'] if part['type'] == 'Plain')
    return reply, f'platform:{bot}:{data["reply_to"]}'


def terminal_conversation(db, bot, runner, ingress, expected):
    deadline = time.monotonic() + 10
    while True:
        rows = db.execute(
            'SELECT status, conversation_id FROM agent_run WHERE bot_id=? AND runner_id=? '
            "AND json_extract(metadata_json, '$.ingress_event_id')=?",
            (bot, runner, ingress),
        ).fetchall()
        if rows and rows[0][0] in ('completed', 'failed', 'cancelled', 'timeout'):
            ((status, conversation),) = rows
            assert status == expected and conversation, (ingress, rows)
            return conversation
        assert time.monotonic() < deadline, (ingress, expected, rows)
        time.sleep(0.05)


def saved_session(db, runner, bot, key):
    deadline = time.monotonic() + 10
    while True:
        row = db.execute(
            'SELECT value_json FROM runner_state WHERE runner_id=? AND bot_id=? '
            "AND scope='conversation' AND state_key=?",
            (runner, bot, key),
        ).fetchone()
        if row:
            return json.loads(row[0])
        assert time.monotonic() < deadline, (runner, key)
        time.sleep(0.05)


def check_cli(mode, log, session, transport):
    events = [json.loads(line) for line in log.read_text().splitlines()]
    methods = [e['method'] for e in events if 'transport' not in e]
    if mode == 'claude':
        assert methods == ['--session-id', '--resume']
        assert all(e['session'] == session for e in events if 'session' in e)
    else:
        start, resume, prompt = (
            ('session/new', 'session/load', 'session/prompt')
            if mode == 'acp'
            else ('thread/start', 'thread/resume', 'turn/start')
        )
        init = ['initialize'] if mode == 'acp' else ['initialize', 'initialized']
        assert methods == [*init, start, prompt, *init, resume, prompt]
        assert next(e for e in events if e['method'] == resume)['incoming'] == session
        if mode == 'acp':
            assert all(e['bearer'] and e['url'].startswith('http://127.0.0.1:') for e in events if 'url' in e)
    assert [e['method'] for e in events if e.get('transport') == transport] == [
        'initialize',
        'notifications/initialized',
        'tools/list',
        'tools/call',
    ]


def check_vendor(mode, events, session):
    if mode == 'dify':
        assert len(session) == 1
        bodies = [e['body'] for e in events if e['path'] == '/dify/v1/chat-messages']
        assert [b['conversation_id'] for b in bodies] == ['', *session.values()]
        assert bodies[0]['user'] == bodies[1]['user']
    elif mode == 'n8n':
        bodies = [e['body'] for e in events if e['path'] == '/n8n/webhook']
        assert [b['session_id'] for b in bodies] == [session, session]
        assert bodies[0]['user_id'] and bodies[0]['user_id'] == bodies[1]['user_id']
    else:
        root = '/multica/api/chat/sessions'
        assert sum(e['path'] == '/multica/api/agents' for e in events) == 1
        assert sum(e['path'] == root for e in events) == 1
        assert sum(e['path'] == f'{root}/{session}/messages' for e in events) == 2
        assert [e['status'] for e in events if e['path'] == f'{root}/{session}/pending-task'] == [
            'queued',
            'running',
            'gone',
        ] * 2


def ensure_plugin_installed(root, directory, client, token, env, plugin):
    source = root / 'plugins/Runner' / plugin
    metadata = yaml.safe_load((source / 'manifest.yaml').read_text())['metadata']
    component = yaml.safe_load((source / 'components/runner/default.yaml').read_text())['metadata']['name']
    runner = f'plugin:{metadata["author"]}/{metadata["name"]}/{component}'
    if runner in _wait_for_qa_runner(client, token, runner_id=runner, timeout=1):
        return runner
    subprocess.run(
        [sys.executable, '-m', 'langbot_plugin.cli.__init__', 'build', '-o', str(directory)],
        cwd=source,
        env=env,
        timeout=30,
        check=True,
    )
    (package,) = directory.glob('*.lbpkg')
    _install_qa_plugin(client, token, package, runner)
    assert runner in _wait_for_qa_runner(client, token, runner_id=runner)
    return runner


@pytest.mark.parametrize('mode', PLUGINS)
def test_external_runner_protocol(deployment, mode):
    run_protocol_case(deployment, mode)


def test_codex_http_mcp_bridge(deployment):
    run_protocol_case(deployment, 'codex', codex_http=True)


def write_log_slices(prefix, offsets):
    if destination := os.environ.get('LANGBOT_PROTOCOL_LOGS'):
        Path(destination).mkdir(parents=True, exist_ok=True)
        for path, offset in offsets.items():
            with path.open('rb') as stream:
                stream.seek(offset)
                (Path(destination) / f'{prefix}-{path.name}').write_bytes(stream.read())


def run_protocol_case(deployment, mode, *, codex_http=False):
    root, work, client, token, env, base, vendor, core, runtime, diagnostics = deployment
    plugin, key, marker = PLUGINS[mode]
    case = 'codex-http' if codex_http else mode
    directory = work / case
    log = directory / 'cli.jsonl'
    with preserve_diagnostics(work, diagnostics / case, cli=log, vendor=vendor):
        directory.mkdir()
        runner = ensure_plugin_installed(root, directory, client, token, env, plugin)
        config = runner_config(mode, directory, base, log)
        if codex_http:
            config['mcp-bridge-transport'] = 'http'
        bot = create_route(client, case, runner, config)
        logs = [work / name for name in SERVICE_LOGS]
        offsets = {path: path.stat().st_size for path in logs}
        start = len(vendor.snapshot())
        first, ingress = chat(client, bot, 'history-seed')
        assert marker in first, first
        with contextlib.closing(sqlite3.connect(work / 'data/langbot.db')) as db:
            conversation = terminal_conversation(db, bot, runner, ingress, 'completed')
            session = saved_session(db, runner, bot, key)
        if mode in ('acp', 'codex', 'claude'):
            reply, _ = chat(client, bot, 'MCP_PROBE')
            assert marker in reply and 'langbot_history_page:history-seed' in reply, reply
            check_cli(mode, log, session, 'http' if mode == 'acp' or codex_http else 'stdio')
            failures = ['SIM_FAIL']
        else:
            followup = 'SIM_NDJSON' if mode == 'n8n' else 'follow-up'
            expected = 'N8N_STREAM_OK' if mode == 'n8n' else marker
            reply, _ = chat(client, bot, followup)
            assert expected in reply, reply
            check_vendor(mode, vendor.snapshot()[start:], session)
            failures = ['SIM_HTTP_500']
            if mode == 'multica':
                failures.append('SIM_TASK_FAIL')
            if mode == 'dify':
                failures.append('SIM_SSE_ERROR')
        write_log_slices(case, offsets)
        with contextlib.closing(sqlite3.connect(work / 'data/langbot.db')) as db:
            for failure in failures:
                vendor_offset = len(vendor.snapshot())
                cli_offset = log.stat().st_size if log.exists() else 0
                reply, ingress = chat(client, bot, failure)
                assert terminal_conversation(db, bot, runner, ingress, 'failed') == conversation
                expected_hint = FAILURE_HINT
                if mode == 'multica' and failure == 'SIM_HTTP_500':
                    expected_hint = 'Agent runner temporarily unavailable. Please try again.'
                assert expected_hint in reply, reply
                if mode in ('acp', 'codex', 'claude'):
                    with log.open('rb') as stream:
                        stream.seek(cli_offset)
                        requests = stream.read().decode()
                else:
                    events = vendor.snapshot()[vendor_offset:]
                    assert all(e.get('auth_ok', True) and e.get('workspace_ok', True) for e in events), events
                    requests = json.dumps(events)
                assert failure in requests, requests
            assert runtime.poll() is None and core.is_running()
            recovery_offsets = {path: path.stat().st_size for path in logs}
            reply, ingress = chat(client, bot, 'after upstream failure')
            assert terminal_conversation(db, bot, runner, ingress, 'completed') == conversation
            assert marker in reply, reply
            write_log_slices(f'{case}-recovery', recovery_offsets)
