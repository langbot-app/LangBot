"""Opt-in acceptance with a real model, the official LocalAgent and isolated OpenSandbox storage."""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager

import httpx
import pytest
import yaml

from langbot.pkg.platform.sources import http_bot_signing as signing
from tests.e2e.utils.local_agent import (
    FAKE_MODEL_UUID,
    LOCAL_RUNNER_ID,
    inject_llm_model,
    local_agent,  # noqa: F401
)
from tests.e2e.utils.runner_runtime import free_port, init_and_auth
from tests.manual.artifact_live_model import live_profile  # noqa: F401


@contextmanager
def _box_process(agent, config, port):
    """Restart the external Box worker with the same receipt directory and a fresh control channel."""
    root = agent.root / 'live-box'
    root.mkdir(exist_ok=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('LANGBOT_BOX_CONTROL_TOKEN', secrets.token_urlsafe(48))
        patch.setenv('API__HOST', '127.0.0.1')
        patch.setenv('API__PORT', str(agent.port))
        patch.setenv('LANGBOT_OPENSANDBOX_PAUSE_SECONDS', '0')
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith('LANGBOT_ARTIFACT_LIVE_')},
            'LANGBOT_BOX_TRUSTED_INSTANCE_UUID': config['system']['instance_id'],
            'LANGBOT_BOX_CONFIG': json.dumps({'backend': 'opensandbox'}),
            'LANGBOT_PLUGIN_FILE_STORAGE_DIR': str(root / 'transfers'),
        }
        with (root / 'worker.log').open('ab') as log:
            worker = subprocess.Popen(
                [
                    sys.executable,
                    '-m',
                    'langbot_plugin.cli.__init__',
                    'box',
                    '--host',
                    '127.0.0.1',
                    '--ws-control-port',
                    str(port),
                    '--instance-id',
                    config['box']['instance_id'],
                    '--data-dir',
                    str(root / 'state'),
                ],
                cwd=root,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 30
                with httpx.Client(trust_env=False, timeout=2) as check:
                    while True:
                        try:
                            if check.get(f'http://127.0.0.1:{port}/healthz').status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        assert worker.poll() is None and time.monotonic() < deadline
                        time.sleep(0.2)
                yield
            finally:
                if worker.poll() is None:
                    worker.terminate()
                    try:
                        worker.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        worker.kill()
                        worker.wait()


def run_scenario(agent, configure_model):
    """Only use a disposable, explicitly selected service and synthetic conversations."""
    if os.environ.get('LANGBOT_LIVE_LOCALAGENT_OPENSANDBOX') != '1':
        pytest.fail('Live LocalAgent + OpenSandbox requires explicit opt-in', pytrace=False)
    if os.environ.get('LANGBOT_OPENSANDBOX_STORAGE') != 'snapshot':
        pytest.fail('This test requires remote snapshot storage', pytrace=False)
    config = yaml.safe_load(agent.config_path.read_text())
    config['api'].update(host='127.0.0.1', port=agent.port, webhook_prefix=f'http://127.0.0.1:{agent.port}')
    config['system']['instance_id'] = str(uuid.uuid4())
    port = free_port()
    config['box'].update(
        instance_id='live-osb-' + uuid.uuid4().hex,
        runtime={'endpoint': f'http://127.0.0.1:{port}'},
        enabled=True,
        backend='opensandbox',
        opensandbox={'allow_writable_rootfs': True},
        workspace_storage={'provider': 'opensandbox'},
        agent_workspaces={'enabled': True},
    )
    config['box']['local'].update(profile='offline', image='')
    agent.config_path.write_text(yaml.safe_dump(config))
    secret = secrets.token_hex(24)
    base = f'http://127.0.0.1:{agent.port}'
    units = [secrets.randbelow(8000) + 1000 for _ in range(3)]
    csv = 'sku,units\n' + ''.join(f'{sku},{value}\n' for sku, value in zip('ABA', units, strict=True))
    amount = units[0] + units[2]
    expected = f'A,{amount}'
    bot_id = None
    receipts = {}
    snapshots = {}

    def register_bot():
        with httpx.Client(base_url=base, timeout=60, trust_env=False) as client:
            token = init_and_auth(client)
            client.headers['Authorization'] = f'Bearer {token}'

            def create(path, data):
                response = client.post('/api/v1/' + path, json=data)
                assert response.status_code == 200
                body = response.json()
                assert body['code'] == 0
                return body['data']['uuid']

            processor = create(
                'agents',
                {
                    'name': 'Stock report',
                    'kind': 'agent',
                    'supported_event_patterns': ['message.*'],
                    'config': {
                        'runner': {'id': LOCAL_RUNNER_ID},
                        'runner_config': {
                            LOCAL_RUNNER_ID: {
                                'model': {'primary': FAKE_MODEL_UUID, 'fallbacks': []},
                                'box-enabled': True,
                                'box-session-id-template': '{global}',
                                'timeout': 150,
                                'max-tool-iterations': 7,
                                'context-window-tokens': 32768,
                            }
                        },
                        'allowed_tools': ['exec'],
                        'allowed_platform_tools': ['event_reply'],
                    },
                },
            )
            return create(
                'platform/bots',
                {
                    'name': 'Stock assistant',
                    'adapter': 'http_bot',
                    'enable': True,
                    'adapter_config': {
                        'inbound_secret': secret,
                        'callback_url': base + '/unused-callback',
                        'signature_required': True,
                        'callback_timeout': 40,
                        'callback_max_retries': 0,
                    },
                    'event_bindings': [
                        {
                            'event_pattern': 'message.received',
                            'target_type': 'agent',
                            'target_uuid': processor,
                            'filters': [],
                            'priority': 0,
                            'enabled': True,
                        }
                    ],
                },
            )

    async def turn(ap, who, task, *, upload=False):
        box = ap.box_service
        components = [{'type': 'Plain', 'text': task}]
        if upload:
            components.append({'type': 'File', 'name': 'stock.csv', 'base64': base64.b64encode(csv.encode()).decode()})
        payload = json.dumps({'session_id': who, 'session_type': 'person', 'message': components}).encode()
        timestamp, signature = signing.sign(secret, payload)
        executions = []
        initial_files = []
        create = box.client.create_session
        execute = box.execute_tool

        async def observe_create(spec, *, action_context):
            assert spec.backend == 'opensandbox' and spec.network.value == 'off'
            assert spec.durable_workspace and spec.durable_workspace.startswith('agent-')
            result = await create(spec, action_context=action_context)
            assert result['backend_name'] == 'opensandbox' and result['durable_turn_tracked']
            receipts[spec.durable_workspace] = (spec, action_context)
            snapshots.setdefault(who, []).append(
                (spec.durable_workspace, result['session_generation'], result['backend_session_id'])
            )
            # Inspect the actual sandbox before the model can create, replace or remove files.
            command = (
                'test ! -e /workspace/stock.py && test ! -L /workspace/stock.py && '
                'test ! -e /workspace/saved.csv && test ! -L /workspace/saved.csv && printf ABSENT'
                if upload or who == 'bob'
                else 'test -s /workspace/stock.py && sha256sum < /workspace/saved.csv'
            )
            check = await box.client.execute(
                spec.model_copy(
                    update={
                        'cmd': command,
                        'session_id': result['session_id'],
                        'expected_session_generation': result['session_generation'],
                    }
                ),
                action_context=action_context,
            )
            initial_files.append(
                check.ok
                and check.stdout.split()[:1]
                == ['ABSENT' if upload or who == 'bob' else hashlib.sha256(csv.encode()).hexdigest()]
            )
            print(f'live initial file check {who} ok={initial_files[-1]}', flush=True)
            return result

        async def observe_exec(*args, **kwargs):
            result = await execute(*args, **kwargs)
            executions.append(result)
            return result

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(box.client, 'create_session', observe_create)
            patch.setattr(box, 'execute_tool', observe_exec)
            async with httpx.AsyncClient(base_url=base, timeout=185, trust_env=False) as http:
                response = await http.post(
                    f'/bots/{bot_id}/sync',
                    content=payload,
                    headers={
                        'Content-Type': 'application/json',
                        signing.HEADER_TIMESTAMP: timestamp,
                        signing.HEADER_SIGNATURE: signature,
                    },
                )
            assert response.status_code == 200
            body = response.json()
            assert body['code'] == 0
            messages = body['data']['message']
        assert initial_files and all(initial_files)
        assert executions and executions[-1]['ok']
        assert who in snapshots
        files = [
            base64.b64decode(c['base64'].split(';base64,')[-1], validate=True) for c in messages if c['type'] == 'File'
        ]
        print(f'live turn {who} completed, exec calls={len(executions)}, files={len(files)}', flush=True)
        return '\n'.join(m['text'] for m in messages if m['type'] == 'Plain'), files, executions[-1]['stdout']

    async def cleanup(ap):
        for spec, action in receipts.values():
            client = ap.box_service.client
            assert await client.delete_durable_workspace(spec, action_context=action, only_if_asleep=True)
            info = await client.get_durable_workspace(spec.durable_workspace, action_context=action)
            assert not info['exists']

    async def first(ap):
        nonlocal bot_id
        try:
            await configure_model(ap)
            bot_id = await asyncio.to_thread(register_bot)
            _, files, _ = await turn(
                ap,
                'alice',
                'Use exec and python3 to read the supplied stock.csv. Sum units for SKU A only. '
                'Save a reusable script /workspace/stock.py and the input /workspace/saved.csv for the next turn. '
                'The script must read saved.csv and print A,<sum> with no header. Run it, save stdout as report.csv, '
                'then call export_box_files to send only report.csv. Do not export the input or script.',
                upload=True,
            )
            assert len(files) == 1 and files[0].decode().strip() == expected
        except BaseException:
            await cleanup(ap)
            raise

    async def after_restart(ap):
        try:
            await configure_model(ap)
            _, files, output = await turn(
                ap,
                'bob',
                'Use exec once to run this read-only shell command exactly as written, then reply with its output: '
                'if test -e /workspace/saved.csv || test -e /workspace/stock.py; then echo PRESENT; else echo ABSENT; fi',
            )
            assert not files
            assert output.strip() == 'ABSENT', (
                f'unexpected isolation marker (length={len(output)}, present={"PRESENT" in output})'
            )
            text, files, output = await turn(
                ap,
                'alice',
                'Use exec to run python3 /workspace/stock.py on the saved data. Do not modify or recreate files. '
                'Reply with the exact output. No attachments.',
            )
            assert not files and output.strip() == expected and expected in text
            (one, generation, remote), (two, next_generation, restored) = snapshots['alice']
            assert one == two and generation != next_generation and remote != restored
            assert snapshots['bob'][0][0] != one
            print(
                f'live verified units={units}, expected={expected}, restored={output.strip()}, owner isolation passed'
            )
        finally:
            await cleanup(ap)

    for phase in (first, after_restart):
        with _box_process(agent, config, port):
            agent.run(phase)

    with agent.ledger() as db:
        runs = db.execute(
            'SELECT runner_id, status, conversation_id FROM agent_run WHERE bot_id=? ORDER BY id', (bot_id,)
        ).fetchall()
        assert len(runs) == 3
        assert all(runner == LOCAL_RUNNER_ID and status == 'completed' for runner, status, _ in runs)
        assert runs[0][2] == runs[2][2] != runs[1][2]
        calls = db.execute(
            'SELECT e.data_json FROM agent_run_event e JOIN agent_run r ON r.run_id=e.run_id '
            'WHERE r.bot_id=? AND e.type=?',
            (bot_id, 'tool.call.completed'),
        ).fetchall()
        completed = (json.loads(row[0]) for row in calls)
        tools = [call['tool_name'] for call in completed if not call.get('error')]
        assert tools.count('exec') >= 3 and 'export_box_files' in tools


def test_live_local_agent_opensandbox(local_agent, live_profile):  # noqa: F811
    from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester

    key, model, provider, base = live_profile

    async def configure(ap):
        requester = LiteLLMRequester(
            ap, {'requester_name': 'litellm', 'custom_llm_provider': provider, 'base_url': base}
        )
        await requester.initialize()
        await inject_llm_model(ap, requester, model_name=model, abilities=['func_call'], ephemeral_token=key)

    run_scenario(local_agent, configure)
