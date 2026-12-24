"""Real HTTP Bot -> Pipeline -> installed Runner -> local vendor protocol."""

from __future__ import annotations

import base64
import configparser
import contextlib
import hashlib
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

from tests.e2e.utils.runner_runtime import free_port, init_and_auth, install_plugin, wait_for_runner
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
    'coze': ('coze-agent', 'external.conversation_id', 'COZE_SIM_OK'),
    'deerflow': ('deerflow-agent', 'external.thread_id', 'DEERFLOW_SIM_OK'),
    'dify': ('dify-agent', 'external.conversation_ids', 'DIFY_SIM_OK'),
    'langflow': ('langflow-agent', 'external.session_id', 'LANGFLOW_SIM_OK'),
    'multica': ('multica-agent', 'multica.session_id', 'MULTICA_SIM_OK'),
    'n8n': ('n8n-agent', 'external.session_id', 'N8N_SIM_OK'),
    'weknora': ('weknora-agent', 'external.session_id', 'WEKNORA_SIM_OK'),
}


WORKER_COVERAGE = """
import os
from pathlib import Path
import coverage
from langbot_plugin.runtime.plugin.worker_launcher import PluginWorkerLauncher

original = PluginWorkerLauncher.create_controller
def covered_controller(self, spec):
    controller = original(self, spec)
    assert controller.args[:3] == ['-m', 'langbot_plugin.cli.__init__', 'run']
    config = Path(os.environ['LANGBOT_PROTOCOL_COVERAGE_DIR']) / 'runners' / '.coveragerc'
    controller.args[:0] = ['-m', 'coverage', 'run', '--rcfile=' + str(config),
                          '--source=' + str(spec.artifact.code_path.resolve())]
    controller.env['PYTHONPATH'] = os.pathsep.join(filter(None, [
        controller.env.get('PYTHONPATH'), str(Path(coverage.__file__).resolve().parents[1]),
    ]))
    return controller

PluginWorkerLauncher.create_controller = covered_controller
"""


def coverage_config(directory, sources):
    directory.mkdir(parents=True, exist_ok=True)
    config = configparser.ConfigParser(interpolation=None)
    config['run'] = {
        'branch': 'True',
        # SQLAlchemy switches greenlets in Core. Thread-only tracing can attribute
        # another frame's line numbers to the current file across those switches.
        'concurrency': 'thread,greenlet' if directory.name == 'core' else 'thread',
        'parallel': 'True',
        'patch': '_exit',
        'sigterm': 'True',
        'source': '\n'.join(map(str, sources)),
        'omit': '*/tests/*',
        'data_file': str(directory / '.coverage'),
    }
    path = directory / '.coveragerc'
    with path.open('w') as stream:
        config.write(stream)
    return path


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
        ports.add(free_port())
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
        core_config = None
        bootstrap = HOST_RUNTIME
        if coverage_dir := os.environ.get('LANGBOT_PROTOCOL_COVERAGE_DIR'):
            coverage_root = Path(coverage_dir).resolve()
            for directory in (coverage_root / 'core', coverage_root / 'runners'):
                for data_file in (directory / '.coverage', *directory.glob('.coverage.*')):
                    if data_file.is_file():
                        data_file.unlink()
            core_config = coverage_config(coverage_root / 'core', [root / 'src/langbot/pkg'])
            coverage_config(coverage_root / 'runners', [root / 'plugins/Runner' / p for p, _, _ in PLUGINS.values()])
            env['LANGBOT_PROTOCOL_COVERAGE_DIR'] = str(coverage_root)
            bootstrap = WORKER_COVERAGE + HOST_RUNTIME
        env['SPACE__DISABLE_TELEMETRY'] = 'true'
        env['LITELLM_LOCAL_MODEL_COST_MAP'] = 'True'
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
                bootstrap,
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
            collect_coverage=core_config is not None,
            coverage_config=core_config,
            debug=False,
            cli_args=['--standalone-runtime'],
            env_overrides=env,
        )

        stack.enter_context(core.require_clean_exit(timeout=30 if core_config is not None else 5))
        with patch.dict(os.environ, env, clear=True):
            assert core.start(), core.get_logs()
        client = stack.enter_context(httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=90, trust_env=False))
        token = init_and_auth(client)
        client.headers['Authorization'] = f'Bearer {token}'
        vendor_url, vendor = stack.enter_context(simulators.vendor_server())
        yield root, work, client, token, env, vendor_url, vendor, core, runtime, diagnostics


def runner_config(mode, work, base, log):
    if mode == 'dify':
        return {'base-url': base + '/dify/v1', 'api-key': 'fixture', 'langbot-assets-enabled': False}
    if mode == 'deerflow':
        return {'api-base': base + '/deerflow', 'api-key': 'fixture'}
    if mode == 'langflow':
        return {
            'base-url': base + '/langflow',
            'api-key': 'fixture',
            'flow-id': 'fixture-flow',
            'langbot-assets-enabled': False,
        }
    if mode == 'weknora':
        return {'base-url': base + '/weknora/api/v1', 'api-key': 'fixture', 'app-type': 'agent'}
    if mode == 'coze':
        return {
            'api-base': base + '/coze',
            'api-key': 'fixture',
            'bot-id': 'fixture-bot',
            'langbot-assets-enabled': False,
        }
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


def create_route(
    client, mode, runner, config, callback_url=None, *, command_settings=None, agent_config=None, group_context=None
):
    if agent_config is None:
        target_type = 'pipeline'
        target = api(client.post('/api/v1/pipelines', json={'name': mode, 'description': ''}))['uuid']
        path = f'/api/v1/pipelines/{target}'
        settings = api(client.get(path))['pipeline']['config']
        settings['ai']['runner'] = {'id': runner, 'expire-time': 0}
        if group_context is not None:
            settings['ai']['runner']['group-context'] = group_context
        settings['ai']['runner_config'] = {runner: config}
        api(client.put(path, json={'config': settings}))
    else:
        target_type = 'agent'
        settings = {'runner': {'id': runner}, 'runner_config': {runner: config}, **agent_config}
        target = api(client.post('/api/v1/agents', json={'name': mode, 'kind': 'agent', 'config': settings}))['uuid']
    bot = api(
        client.post(
            '/api/v1/platform/bots',
            json={
                'name': mode,
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {
                    **({'callback_url': callback_url} if callback_url else {}),
                    'signature_required': True,
                    'inbound_secret': 'fixture-signature',
                    'callback_timeout': 3,
                },
                **({'command_settings': command_settings} if command_settings else {}),
                'message_policy': {
                    'output': {'misc': {'exception-handling': 'show-hint', 'failure-hint': FAILURE_HINT}}
                },
                'event_bindings': [
                    {
                        'id': 'protocol',
                        'event_pattern': 'message.received',
                        'target_type': target_type,
                        'target_uuid': target,
                    }
                ],
            },
        )
    )['uuid']
    return bot


def send_message(client, bot, text, *, sync=True, image=None, session_type='person'):
    message = [{'type': 'Plain', 'text': text}]
    if image:
        message.append({'type': 'Image', 'url': image})
    session = f'session-{bot}'
    payload = {'session_type': session_type, 'session_id': session, 'message': message}
    if session_type == 'group':
        # The group and sender must be distinct or a switch to sender-scoped identity could go unnoticed.
        payload['sender'] = {'id': 'member-' + bot}
    body = json.dumps(payload).encode()
    response = client.post(
        f'/bots/{bot}' + ('/sync' if sync else ''), content=body, headers=signed_headers(body, 'fixture-signature')
    )
    assert response.status_code == (200 if sync else 202), response.text
    data = api(response)
    assert data['session_id'] == session
    return data


def chat(client, bot, text, *, image=None, session_type='person'):
    data = send_message(client, bot, text, image=image, session_type=session_type)
    assert data['reply_to'], data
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


def check_cli(mode, log, session, transport, *, daemon=False):
    events = [json.loads(line) for line in log.read_text().splitlines()]
    cli_events = [e for e in events if 'transport' not in e]
    assert all(e.get('daemon') is daemon for e in cli_events), cli_events
    methods = [e['method'] for e in cli_events]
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
        first, second = [e for e in events if e['path'] == '/dify/v1/chat-messages']
        assert first['body']['user'] == second['body']['user']
        issued = first['response_conversation_id']
        assert issued and first['body']['conversation_id'] == '' and second['body']['conversation_id'] == issued
        assert list(session.values()) == [issued]
    elif mode == 'deerflow':
        assert sum(e['path'] == '/deerflow/api/langgraph/threads' for e in events) == 1
        assert sum(e['path'] == f'/deerflow/api/langgraph/threads/{session}/runs/stream' for e in events) == 2
    elif mode == 'langflow':
        bodies = [e['body'] for e in events if e['path'] == '/langflow/api/v1/run/fixture-flow']
        assert len(bodies) == 2 and bodies[1]['session_id'] == session
    elif mode == 'weknora':
        assert sum(e['path'] == '/weknora/api/v1/sessions' for e in events) == 1
        assert sum(e['path'] == f'/weknora/api/v1/agent-chat/{session}' for e in events) == 2
    elif mode == 'coze':
        first, second = [e for e in events if e['path'] == '/coze/v3/chat']
        assert first['body']['user_id'] and first['body']['user_id'] == second['body']['user_id']
        issued = first['response_conversation_id']
        assert issued and first['conversation_id'] == '' and second['conversation_id'] == issued
        assert session == issued
    elif mode == 'n8n':
        first, second = [e['body'] for e in events if e['path'] == '/n8n/webhook']
        assert first['user_id'] and first['user_id'] == second['user_id']
        assert first['session_id'] and first['session_id'] == second['session_id']
        assert session == first['session_id']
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
    if runner in wait_for_runner(client, token, runner_id=runner, timeout=1):
        return runner
    subprocess.run(
        [sys.executable, '-m', 'langbot_plugin.cli.__init__', 'build', '-o', str(directory)],
        cwd=source,
        env=env,
        timeout=30,
        check=True,
    )
    (package,) = directory.glob('*.lbpkg')
    if coverage_dir := env.get('LANGBOT_PROTOCOL_COVERAGE_DIR'):
        with package.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        rcfile = Path(coverage_dir) / 'runners/.coveragerc'
        config = configparser.ConfigParser(interpolation=None)
        config.read(rcfile)
        if not config.has_section('paths'):
            config.add_section('paths')
        config['paths'][plugin] = f'{source}\n*/artifacts/sha256/{digest}/code'
        with rcfile.open('w') as stream:
            config.write(stream)
    install_plugin(client, token, package, runner)
    assert runner in wait_for_runner(client, token, runner_id=runner)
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


def wait_for_pipeline_status(db, bot, ingress, expected):
    # A sync reply and the AgentRun verdict can both precede the pipeline's
    # final error log. Keep the recovery slice tied to the actual next turn.
    wait_for(
        lambda: db.execute(
            "SELECT status FROM monitoring_messages WHERE bot_id=? AND event_id=? AND role='user'",
            (bot, ingress),
        ).fetchall()
        == [(expected,)],
        f'Pipeline did not record exactly one {expected} user message for {ingress}',
    )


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
            reply, followup_ingress = chat(client, bot, 'MCP_PROBE')
            assert marker in reply and 'langbot_history_page:history-seed' in reply, reply
            check_cli(mode, log, session, 'http' if mode == 'acp' or codex_http else 'stdio')
            failures = ['SIM_FAIL']
        else:
            followup = 'SIM_NDJSON' if mode == 'n8n' else 'follow-up'
            expected = 'N8N_STREAM_OK' if mode == 'n8n' else marker
            reply, followup_ingress = chat(client, bot, followup)
            assert expected in reply, reply
            check_vendor(mode, vendor.snapshot()[start:], session)
            failures = ['SIM_HTTP_500']
            if mode == 'multica':
                failures.append('SIM_TASK_FAIL')
            if mode in ('dify', 'coze', 'weknora', 'deerflow'):
                failures.append('SIM_SSE_ERROR')
        with contextlib.closing(sqlite3.connect(work / 'data/langbot.db')) as db:
            wait_for_pipeline_status(db, bot, followup_ingress, 'success')
            write_log_slices(case, offsets)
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
                wait_for_pipeline_status(db, bot, ingress, 'error')
            assert runtime.poll() is None and core.is_running()
            recovery_offsets = {path: path.stat().st_size for path in logs}
            reply, ingress = chat(client, bot, 'after upstream failure')
            assert terminal_conversation(db, bot, runner, ingress, 'completed') == conversation
            assert marker in reply, reply
            wait_for_pipeline_status(db, bot, ingress, 'success')
            write_log_slices(f'{case}-recovery', recovery_offsets)


@contextlib.contextmanager
def protocol_route(
    deployment, case, mode, overrides=None, *, command_settings=None, agent_config=None, group_context=None
):
    root, work, client, token, env, base, vendor, _, _, diagnostics = deployment
    directory = work / case
    directory.mkdir()
    log = directory / 'cli.jsonl'
    with preserve_diagnostics(work, diagnostics / case, cli=log, vendor=vendor):
        runner = ensure_plugin_installed(root, directory, client, token, env, PLUGINS[mode][0])
        config = runner_config(mode, directory, base, log)
        config.update(overrides or {})
        if isinstance(command_settings, dict):
            author_name = runner.removeprefix('plugin:').rsplit('/', 1)[0]
            command_settings = {
                **command_settings,
                'processors': command_settings.get('processors') or [{'plugin_id': author_name, 'enabled': True}],
            }
        bot = create_route(
            client,
            case,
            runner,
            config,
            base + '/callback/' + case,
            command_settings=command_settings,
            agent_config=agent_config,
            group_context=group_context,
        )
        offsets = {work / name: (work / name).stat().st_size for name in SERVICE_LOGS}
        try:
            with contextlib.closing(sqlite3.connect(work / 'data/langbot.db')) as db:
                yield client, bot, runner, db, directory
        finally:
            write_log_slices(case, offsets)


def wait_for(predicate, label):
    deadline = time.monotonic() + 15
    while not predicate():
        assert time.monotonic() < deadline, label
        time.sleep(0.05)


def callback(vendor, case, bot, marker):
    deadline = time.monotonic() + 30
    while True:
        path, data = vendor.callbacks.get(timeout=max(0, deadline - time.monotonic()))
        if path != '/callback/' + case:
            continue
        assert data['session_id'] == f'session-{bot}'
        if not data['is_final']:
            continue
        if marker in ''.join(part.get('text', '') for part in data['message']):
            return data


def test_direct_agent_assets(deployment):
    case = 'direct-agent-assets'
    agent = {
        'allowed_skills': ['visible'],
        'allowed_tools': ['activate'],
        'allowed_workspace_operations': ['bot.list', 'skill.create'],
    }
    with protocol_route(deployment, case, 'codex', agent_config=agent) as (client, bot, runner, db, _):
        with contextlib.ExitStack() as cleanup:
            for name in ('visible', 'hidden'):
                body = {'name': name, 'instructions': f'fixture-instructions-{name}'}
                skill = api(client.post('/api/v1/skills', json=body))['skill']
                cleanup.callback(client.delete, f'/api/v1/skills/{name}')
                if name == 'visible':
                    revision = skill['revision']
            cleanup.callback(client.delete, '/api/v1/skills/runner-created')
            first = send_message(client, bot, 'WORKSPACE_MCP_PROBE', sync=False)['accepted_message_id']
            callback(deployment[6], case, bot, 'WORKSPACE_OK')
            terminal_conversation(db, bot, runner, f'platform:{bot}:{first}', 'completed')
            (data,) = db.execute('SELECT metadata_json FROM agent_run WHERE bot_id=?', (bot,)).fetchone()
            metadata = json.loads(data)
            assert metadata['activated_skills'] == {'visible': revision}
            diagnostics = metadata['runner_diagnostics']
            created = api(client.get('/api/v1/skills/runner-created'))['skill']
            assert created['instructions'].strip() == 'Saved by the external Runner'
            assert diagnostics['granted']['workspace_operations'] == 2
            assert diagnostics['granted']['skills'] == 1
            assert diagnostics['skill_activation'] is True
            assert diagnostics['steering'] == 'turn_boundary'


@pytest.mark.parametrize(
    'mode, direct',
    [
        pytest.param('acp', False, id='acp'),
        pytest.param('codex', False, id='codex'),
        pytest.param('claude', False, id='claude'),
        pytest.param('codex', True, id='direct-agent'),
    ],
)
def test_steering(deployment, mode, direct):
    case = 'direct-agent-steering' if direct else mode + '-steering'
    agent = {} if direct else None
    followup = 'STEER_FOLLOWUP'
    with protocol_route(deployment, case, mode, agent_config=agent) as (client, bot, runner, db, directory):
        first = send_message(client, bot, 'STEER_HOLD', sync=False)['accepted_message_id']
        wait_for((directory / 'steer-ready').exists, 'native prompt did not start')
        send_message(client, bot, followup, sync=False)
        query = (
            "SELECT json_extract(metadata_json, '$.steering.status'), json_extract(metadata_json, '$.steering.delivery_id') "
            'FROM event_log WHERE bot_id=? AND input_summary=? ORDER BY id DESC LIMIT 1'
        )

        def state():
            return db.execute(query, (bot, followup)).fetchone()

        try:
            wait_for(lambda: state() and state()[0] == 'queued', 'follow-up did not enter steering queue')
        finally:
            (directory / 'steer-release').touch()
        callback(deployment[6], case, bot, 'STEERED_OK')
        terminal_conversation(db, bot, runner, f'platform:{bot}:{first}', 'completed')
        assert db.execute('SELECT status FROM agent_run WHERE bot_id=?', (bot,)).fetchall() == [('completed',)]
        assert state()[0] == 'acknowledged' and state()[1]
        session = saved_session(db, runner, bot, PLUGINS[mode][1])
        events = [json.loads(line) for line in (directory / 'cli.jsonl').read_text().splitlines()]
        resume = {'acp': 'session/load', 'codex': 'thread/resume', 'claude': '--resume'}[mode]
        assert any(e['method'] == resume and e.get('incoming', e.get('session')) == session for e in events)


@pytest.mark.parametrize(
    'mode,probe,prompt,answer,marker',
    [
        ('codex', 'APPROVAL_PROBE', 'Reply 1 to approve once or 2 to reject.', '1', 'CODEX_APPROVAL_OK'),
        (
            'codex',
            'FILE_CHANGE_REJECT_PROBE',
            'Reply 1 to approve once or 2 to reject.',
            '2',
            'CODEX_FILE_CHANGE_REJECTED',
        ),
        ('codex', 'QUESTION_PROBE', 'Choose fixture color', 'violet', 'CODEX_QUESTION_OK'),
        ('claude', 'QUESTION_PROBE', 'Choose fixture color', 'violet', 'CLAUDE_QUESTION_OK'),
    ],
)
def test_interaction(deployment, mode, probe, prompt, answer, marker):
    case = mode + '-' + probe.lower()
    config = {'approval-policy': 'on-request'} if mode == 'codex' else {}
    with protocol_route(deployment, case, mode, config) as (client, bot, runner, db, _):
        first = send_message(client, bot, probe, sync=False)['accepted_message_id']
        callback(deployment[6], case, bot, prompt)
        send_message(client, bot, answer, sync=False)
        callback(deployment[6], case, bot, marker)
        terminal_conversation(db, bot, runner, f'platform:{bot}:{first}', 'completed')


def test_acp_permission(deployment):
    config = {'permission-decision': 'allow_once'}
    with protocol_route(deployment, 'acp-permission', 'acp', config) as (client, bot, runner, db, _):
        reply, ingress = chat(client, bot, 'PERMISSION_PROBE')
        assert 'ACP_PERMISSION_OK' in reply
        terminal_conversation(db, bot, runner, ingress, 'completed')


@pytest.mark.parametrize('mode', ['dify', 'n8n', 'langflow', 'coze'])
def test_asset_gateway(deployment, mode):
    port = free_port()
    vendor = deployment[6]
    path = {
        'dify': '/dify/v1/chat-messages',
        'n8n': '/n8n/webhook',
        'langflow': '/langflow/api/v1/run/fixture-flow',
        'coze': '/coze/v3/chat',
    }[mode]
    with vendor.lock:
        vendor.gateways[path] = f'http://127.0.0.1:{port}/mcp'
    config = {
        'langbot-assets-enabled': True,
        'langbot-assets-gateway-host': '127.0.0.1',
        'langbot-assets-gateway-port': port,
    }
    with protocol_route(deployment, mode + '-gateway', mode, config) as (client, bot, runner, db, _):
        reply, ingress = chat(client, bot, 'history-seed')
        assert PLUGINS[mode][2] in reply
        terminal_conversation(db, bot, runner, ingress, 'completed')
        reply, ingress = chat(client, bot, 'ASSET_GATEWAY_PROBE')
        assert 'langbot_history_page:history-seed' in reply
        terminal_conversation(db, bot, runner, ingress, 'completed')


@pytest.mark.parametrize('mode', ['dify', 'codex', 'acp', 'coze'])
def test_inbound_attachment(deployment, mode):
    with protocol_route(deployment, mode + '-attachment', mode) as (client, bot, runner, db, _):
        reply, ingress = chat(client, bot, 'ATTACHMENT_PROBE', image=deployment[5] + '/assets/probe.png')
        assert 'ATTACHMENT_OK' in reply
        terminal_conversation(db, bot, runner, ingress, 'completed')


SCHEDULED_CHAT_PATHS = {'dify': '/dify/v1/chat-messages', 'coze': '/coze/v3/chat', 'n8n': '/n8n/webhook'}


def check_scheduled_request(mode, events, instruction):
    """Inspect the actual turn sent to the vendor, independently of its simulated answer."""
    (body,) = [e['body'] for e in events if e['method'] == 'POST' and e['path'] == SCHEDULED_CHAT_PATHS[mode]]
    assert body['user' if mode == 'dify' else 'user_id']
    if mode == 'dify':
        assert body['query'] == instruction
    elif mode == 'coze':
        assert body['additional_messages'] == [{'role': 'user', 'content': instruction, 'content_type': 'text'}]
    else:
        assert body['chatInput'] == body['message'] == body['user_message_text'] == instruction


@pytest.mark.parametrize(
    'mode,target_type,with_history,member_isolation',
    [
        pytest.param(
            mode,
            target_type,
            with_history,
            member_isolation,
            id=mode + suffix,
            marks=pytest.mark.contract(f'schedule_{mode}_{contract}'),
        )
        # Keep the original six node IDs and require the two previously missing combinations too.
        for target_type, with_history, member_isolation, suffix, contract in (
            ('group', False, False, '', 'new'),
            ('person', True, False, '-history', 'history'),
            ('person', False, False, '-person-new', 'person_new'),
            ('group', True, False, '-group-history', 'group_history'),
            ('group', True, True, '-member-isolation', 'member_isolation'),
        )
        for mode in SCHEDULED_CHAT_PATHS
    ],
)
def test_scheduled_conversation(deployment, mode, target_type, with_history, member_isolation):
    """Verify continuation in both directions and preserve per-member group isolation."""
    from tests.e2e.test_scheduled_tasks_e2e import INTERVAL, SCHEDULES, _terminal_run

    vendor = deployment[6]
    case = f'{mode}-schedule-{target_type}' + ('-history' if with_history else '-new')
    _, key, marker = PLUGINS[mode]
    if member_isolation:
        case += '-isolated'
    config = {'user-id-source': 'sender' if member_isolation else 'legacy-session'}
    group_context = 'member' if member_isolation else 'group'
    with protocol_route(deployment, case, mode, config, group_context=group_context) as (client, bot, runner, db, _):
        start = len(vendor.snapshot())
        target_id = f'session-{bot}'
        conversation = f'{target_type}_{target_id}'

        def normal_turn(text):
            reply, ingress = chat(client, bot, text, session_type=target_type)
            assert marker in reply, reply
            assert terminal_conversation(db, bot, runner, ingress, 'completed') == conversation

        if with_history:
            normal_turn('history-seed')
            session = saved_session(db, runner, bot, key)

        scheduled_start = len(vendor.snapshot())
        instruction = ('SIM_NDJSON ' if mode == 'n8n' else '') + f'汇总今天的工单 {bot}'
        answer = 'N8N_STREAM_OK' if mode == 'n8n' else marker
        action = {
            'type': 'conversation',
            'bot_uuid': bot,
            'target': {'target_type': target_type, 'target_id': target_id},
            'processor': {'mode': 'route'},
            'instruction': instruction,
            'allow_skip': False,
        }
        task_id = api(client.post(SCHEDULES, json={**INTERVAL, 'name': case, 'action_spec': action}))['uuid']
        url = f'{SCHEDULES}/{task_id}'
        try:
            run_id = api(client.post(url + '/trigger'))['uuid']
            run = _terminal_run(client, {}, task_id, run_id)
            assert run['status'] == 'completed' and run['agent_run_id'], run
            assert db.execute(
                'SELECT status, conversation_id FROM agent_run WHERE run_id=? AND bot_id=? AND runner_id=?',
                (run['agent_run_id'], bot, runner),
            ).fetchall() == [('completed', conversation)]
            check_scheduled_request(mode, vendor.snapshot()[scheduled_start:], instruction)
            assert run['result_summary'] == answer, run
            delivered = callback(vendor, case, bot, answer)
            assert delivered['reply_to'] == '' and delivered['stream'] is False, delivered
            assert delivered['message'] == [{'type': 'Plain', 'text': answer}]
        finally:
            api(client.delete(url))

        if not with_history:
            session = saved_session(db, runner, bot, key)
        if member_isolation or not with_history:
            normal_turn('after-scheduled-turn')

        events = vendor.snapshot()[start:]
        if member_isolation:
            # A group-wide schedule must never join a member's private provider
            # conversation. The member must still resume their own session afterwards.
            seed, timer, resumed = [e for e in events if e['path'] == SCHEDULED_CHAT_PATHS[mode]]
            identity = 'user' if mode == 'dify' else 'user_id'
            assert timer['body'][identity] != seed['body'][identity]
            if mode == 'n8n':
                assert timer['body']['session_id'] and timer['body']['session_id'] != seed['body']['session_id']
            else:
                assert (timer['body'] if mode == 'dify' else timer)['conversation_id'] == ''
                assert timer['response_conversation_id'] != seed['response_conversation_id']
            check_vendor(mode, [seed, resumed], session)
        else:
            check_vendor(mode, events, session)
        assert [e['body'] for e in events if e['path'] == '/callback/' + case] == [delivered]


@pytest.mark.parametrize('app', ['workflow', 'chatflow'])
def test_dify_app(deployment, app):
    config = {'app-type': app, 'remove-think': True, 'show-citations': True}
    with protocol_route(deployment, 'dify-' + app, 'dify', config) as (client, bot, runner, db, _):
        reply, ingress = chat(client, bot, app.upper() + '_PROBE')
        assert app.upper() + '_OK' in reply
        if app == 'chatflow':
            assert 'hidden' not in reply and 'Fixture handbook' in reply
        terminal_conversation(db, bot, runner, ingress, 'completed')


@pytest.mark.parametrize(
    'auth,credentials',
    [
        ('basic', {'basic-username': 'fixture', 'basic-password': 'pass'}),
        ('jwt', {'jwt-secret': simulators.JWT_SECRET, 'jwt-algorithm': 'HS256'}),
        ('header', {'header-name': 'X-N8N-Fixture', 'header-value': 'fixture-value'}),
    ],
)
def test_n8n_auth(deployment, auth, credentials):
    with protocol_route(deployment, 'n8n-' + auth, 'n8n', {'auth-type': auth, **credentials}) as (
        client,
        bot,
        runner,
        db,
        _,
    ):
        reply, ingress = chat(client, bot, 'AUTH_' + auth)
        assert 'AUTH_OK' in reply
        terminal_conversation(db, bot, runner, ingress, 'completed')


@contextlib.contextmanager
def daemon_worker(deployment, mode, case, *, command_settings=None, overrides=None):
    root, _, _, token, env, _, _, *_ = deployment
    plugin = PLUGINS[mode][0]
    with protocol_route(
        deployment,
        case,
        mode,
        {'location': 'daemon', 'daemon-id': case, **(overrides or {})},
        command_settings=command_settings,
    ) as (
        client,
        bot,
        runner,
        db,
        directory,
    ):
        port = free_port()
        author_name = runner.removeprefix('plugin:').rsplit('/', 1)[0]
        path = f'/api/v1/plugins/{author_name}/config'
        original = api(client.get(path))['config']
        daemon_config = {
            'daemon-enabled': True,
            'daemon-host': '127.0.0.1',
            'daemon-port': port,
            'daemon-token': 'fixture-daemon-token',
        }

        def wait_for_worker():
            assert runner in wait_for_runner(client, token, runner_id=runner), f'{runner} did not re-register'

        def restore_config():
            wait_for_worker()
            api(client.put(path, json=original))
            wait_for_worker()

        with contextlib.ExitStack() as stack:
            api(client.put(path, json={**original, **daemon_config}))
            stack.callback(restore_config)
            wait_for_worker()
            args = [sys.executable]
            if coverage_dir := env.get('LANGBOT_PROTOCOL_COVERAGE_DIR'):
                args.extend(['-m', 'coverage', 'run', '--rcfile=' + str(Path(coverage_dir) / 'runners/.coveragerc')])
            args.extend(
                [
                    str(root / 'plugins/Runner' / plugin / 'daemon.py'),
                    '--url',
                    f'ws://127.0.0.1:{port}',
                    '--daemon-id',
                    case,
                    '--token',
                    daemon_config['daemon-token'],
                    '--reconnect-delay',
                    '0.25',
                ]
            )
            daemon_log = deployment[-1] / case / 'daemon.log'
            daemon_log.parent.mkdir(parents=True, exist_ok=True)
            output = stack.enter_context(daemon_log.open('wb'))
            daemon = stack.enter_context(
                subprocess.Popen(
                    args,
                    cwd=directory,
                    env={**env, 'LANGBOT_FIXTURE_DAEMON': '1', 'PYTHONUNBUFFERED': '1'},
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            )

            def stop():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(daemon.pid, signal.SIGTERM)
                try:
                    daemon.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(daemon.pid, signal.SIGKILL)
                    daemon.wait()

            stack.callback(stop)

            def registered():
                assert daemon.poll() is None, f'Daemon exited with {daemon.returncode}; see {daemon_log}'
                return f'Connected to daemon hub as {case}' in daemon_log.read_text(errors='replace')

            yield (
                client,
                bot,
                runner,
                db,
                directory,
                lambda: wait_for(registered, f'Daemon registration timed out; see {daemon_log}'),
            )


@pytest.mark.parametrize('mode', ['acp', 'codex', 'claude'])
def test_daemon(deployment, mode):
    vendor = deployment[6]
    case = mode + '-daemon'
    _, key, marker = PLUGINS[mode]
    with daemon_worker(deployment, mode, case) as (client, bot, runner, db, directory, wait_registered):
        # The first daemon-mode invocation starts the worker's hub.
        first = send_message(client, bot, 'history-seed', sync=False)['accepted_message_id']
        wait_registered()
        callback(vendor, case, bot, marker)
        conversation = terminal_conversation(db, bot, runner, f'platform:{bot}:{first}', 'completed')
        session = saved_session(db, runner, bot, key)
        reply, ingress = chat(client, bot, 'MCP_PROBE')
        assert marker in reply and 'langbot_history_page:history-seed' in reply
        assert terminal_conversation(db, bot, runner, ingress, 'completed') == conversation
        check_cli(mode, directory / 'cli.jsonl', session, 'http', daemon=True)


def test_acp_session_commands(deployment):
    vendor = deployment[6]
    case = 'acp-session-cmds'
    key, marker = PLUGINS['acp'][1:]
    commands = {'enabled': True, 'prefixes': ['/'], 'builtin': {'new': {'enabled': False}}}
    with daemon_worker(deployment, 'acp', case, command_settings=commands) as (
        client,
        bot,
        runner,
        db,
        directory,
        wait_registered,
    ):
        first = send_message(client, bot, 'history-seed', sync=False)['accepted_message_id']
        wait_registered()
        callback(vendor, case, bot, marker)
        terminal_conversation(db, bot, runner, f'platform:{bot}:{first}', 'completed')
        s1 = saved_session(db, runner, bot, key)

        listing, _ = chat(client, bot, '/list')
        assert 'Fixture ACP 1' in listing, listing

        created, _ = chat(client, bot, '/new')
        assert 'ACP' in created, created

        second, ingress2 = chat(client, bot, 'second session turn')
        assert marker in second, second
        terminal_conversation(db, bot, runner, ingress2, 'completed')
        wait_for(lambda: saved_session(db, runner, bot, key) != s1, 'second ACP session was not persisted')
        s2 = saved_session(db, runner, bot, key)
        assert s2 != s1

        listing2, _ = chat(client, bot, '/list')
        assert 'Fixture ACP 2' in listing2 and 'Fixture ACP 1' in listing2, listing2

        switched, _ = chat(client, bot, '/switch 2')
        assert s1 in switched, switched

        resumed, ingress3 = chat(client, bot, 'switched back turn')
        assert f'{marker} {s1}' in resumed, resumed
        terminal_conversation(db, bot, runner, ingress3, 'completed')

        deleted, _ = chat(client, bot, '/delete')
        assert s1 in deleted, deleted

        events = [
            json.loads(line) for line in (directory / 'cli.jsonl').read_text().splitlines() if 'transport' not in line
        ]
        assert all(e.get('daemon') is True for e in events), events
        assert sum(e['method'] == 'session/list' for e in events) >= 2
        assert any(e['method'] == 'session/load' and e['incoming'] == s1 for e in events)
        assert any(e['method'] == 'session/delete' and e['session'] == s1 for e in events)


def test_dify_agent_and_stale_recovery(deployment):
    vendor = deployment[6]
    case = 'dify-agent-stale'
    key = PLUGINS['dify'][1]
    with protocol_route(deployment, case, 'dify', {'app-type': 'agent'}) as (client, bot, runner, db, _):
        first_start = len(vendor.snapshot())
        first = send_message(client, bot, 'AGENT_PROBE', sync=False)['accepted_message_id']
        first_ingress = f'platform:{bot}:{first}'
        deadline = time.monotonic() + 30
        callbacks = []
        has_final_text = False
        images = []
        while not (has_final_text and images):
            path, data = vendor.callbacks.get(timeout=max(0, deadline - time.monotonic()))
            if path != '/callback/' + case:
                continue
            assert data['session_id'] == f'session-{bot}'
            callbacks.append(data)
            text = ''.join(part.get('text', '') for part in data['message'])
            if data['is_final'] and 'AGENT_OK' in text:
                has_final_text = True
            images.extend(part for part in data['message'] if part.get('type') == 'Image')
        downloads = [e for e in vendor.snapshot()[first_start:] if e['method'] == 'GET']
        assert len(downloads) == 1, vendor.snapshot()[first_start:]
        assert downloads[0]['path'] == '/dify' + simulators.DIFY_FILE_PATH
        assert downloads[0]['auth_present'] is False and downloads[0]['raw_query'] == simulators.DIFY_FILE_QUERY
        assert len(images) == 1 and not images[0].get('url'), images
        encoded_image = str(images[0].get('base64', ''))
        assert encoded_image.startswith('data:image/png;base64,'), images
        assert base64.b64decode(encoded_image.split(',', 1)[1]) == simulators.PNG
        terminal_conversation(db, bot, runner, first_ingress, 'completed')
        run_id = db.execute(
            "SELECT run_id FROM agent_run WHERE bot_id=? AND runner_id=? AND json_extract(metadata_json, '$.ingress_event_id')=?",
            (bot, runner, first_ingress),
        ).fetchone()[0]
        completed_events = db.execute(
            "SELECT data_json FROM agent_run_event WHERE run_id=? AND type='message.completed'",
            (run_id,),
        ).fetchall()
        assert len(completed_events) == 1
        assert len(json.loads(completed_events[0][0]).get('file_ids') or []) == 1
        wait_for(lambda: len(saved_session(db, runner, bot, key)) == 1, 'initial dify session not persisted')
        before = saved_session(db, runner, bot, key)

        start = len(vendor.snapshot())
        reply, ingress = chat(client, bot, 'STALE_404_PROBE')
        assert 'DIFY_SIM_OK' in reply, reply
        terminal_conversation(db, bot, runner, ingress, 'completed')
        wait_for(lambda: saved_session(db, runner, bot, key) != before, 'recovered dify session not persisted')
        after = saved_session(db, runner, bot, key)
        assert after != before
        assert list(after.keys()) == list(before.keys()) and len(after) == 1
        recovered_id = next(iter(after.values()))
        assert recovered_id and recovered_id != next(iter(before.values()))
        calls = [
            e['body']['conversation_id'] for e in vendor.snapshot()[start:] if e['path'] == '/dify/v1/chat-messages'
        ]
        assert calls == [*before.values(), '']


def test_multica_issues_and_commands(deployment):
    vendor = deployment[6]
    case = 'multica-depth'
    key = PLUGINS['multica'][1]
    overrides = {'expand-issues': True, 'progress-mode': 'messages'}
    with protocol_route(deployment, case, 'multica', overrides) as (client, bot, runner, db, _):
        start = len(vendor.snapshot())
        card, _ = chat(client, bot, 'FIX-42')
        assert 'FIX-42' in card and 'Fixture Issue 42' in card, card
        assert sum(e['path'] == '/multica/api/chat/sessions' for e in vendor.snapshot()[start:]) == 0

        help_text, _ = chat(client, bot, '/multica help')
        assert '/multica agents' in help_text and '/multica use' in help_text and '/multica new' in help_text, help_text

        agents_text, _ = chat(client, bot, '/multica agents')
        assert 'Protocol Agent' in agents_text and 'Second Agent' in agents_text, agents_text

        switched_text, _ = chat(client, bot, '/multica use Second Agent')
        assert 'Second Agent' in switched_text, switched_text

        first = send_message(client, bot, 'first depth turn', sync=False)['accepted_message_id']
        callback(vendor, case, bot, 'Second Agent')
        callback(vendor, case, bot, 'MULTICA_SIM_OK agent-2')
        terminal_conversation(db, bot, runner, f'platform:{bot}:{first}', 'completed')
        s1 = saved_session(db, runner, bot, key)

        reset_text, _ = chat(client, bot, '/multica new')
        assert reset_text, reset_text
        wait_for(lambda: saved_session(db, runner, bot, key) == '', 'multica session was not cleared')

        start2 = len(vendor.snapshot())
        second = send_message(client, bot, 'after reset turn', sync=False)['accepted_message_id']
        callback(vendor, case, bot, 'Second Agent')
        callback(vendor, case, bot, 'MULTICA_SIM_OK agent-2')
        terminal_conversation(db, bot, runner, f'platform:{bot}:{second}', 'completed')
        assert sum(e['path'] == '/multica/api/chat/sessions' for e in vendor.snapshot()[start2:]) == 1
        assert saved_session(db, runner, bot, key) != s1


@pytest.mark.parametrize('mode', ['codex', 'claude'])
def test_coding_non_streaming(deployment, mode):
    vendor = deployment[6]
    case = f'{mode}-non-streaming'
    _, key, marker = PLUGINS[mode]
    with protocol_route(deployment, case, mode, {'streaming': False}) as (
        client,
        bot,
        runner,
        db,
        _,
    ):
        first = send_message(client, bot, 'NON_STREAM_PROBE', sync=False)['accepted_message_id']
        deadline = time.monotonic() + 30
        callbacks = []
        while True:
            path, data = vendor.callbacks.get(timeout=max(0, deadline - time.monotonic()))
            if path != '/callback/' + case:
                continue
            callbacks.append(data)
            if data['is_final']:
                break
        assert len(callbacks) == 1 and callbacks[0]['is_final'] is True, callbacks
        reply1 = ''.join(part.get('text', '') for part in callbacks[0]['message'] if part.get('type') == 'Plain')
        assert marker in reply1, reply1
        conversation = terminal_conversation(db, bot, runner, f'platform:{bot}:{first}', 'completed')
        session = saved_session(db, runner, bot, key)

        reply2, ingress2 = chat(client, bot, 'follow-up')
        assert marker in reply2, reply2
        assert terminal_conversation(db, bot, runner, ingress2, 'completed') == conversation
        assert saved_session(db, runner, bot, key) == session
