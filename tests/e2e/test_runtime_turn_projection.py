"""Inspect actual ACP prompts after the Host projection and a real lbctl transport."""

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from websockets.asyncio.server import serve

from langbot.pkg.agent.assignment import DelegationSpec, assignment_event
from langbot.pkg.agent.runner.context_extensions import prepare_run_context, snapshot_turn_context
from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.runtime_catalog import harness_catalog, runtime_descriptor
from langbot.pkg.agent.runner.runtime_gateway import gateway_for
from langbot.pkg.agent.runner.runtime_invocation import invoke_runtime
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.agent.schedule_event import build_schedule_event
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.schedule.spi import ScheduledExecutionContext

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not os.environ.get('LANGBOT_TEST_LBCTL'), reason='requires the paired lbctl binary'),
]

PEER = """
import json, sys, uuid

def send(**data):
    print(json.dumps({'jsonrpc': '2.0', **data}), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method, params = request['method'], request['params']
    if method == 'initialize':
        result = {'protocolVersion': 1, 'agentCapabilities': {'loadSession': True}}
    elif method in ('session/new', 'session/load'):
        mode = method
        session = params['sessionId'] if mode == 'session/load' else uuid.uuid4().hex
        result = {'sessionId': session}
    elif method == 'session/prompt':
        assert params['sessionId'] == session
        receipt = json.dumps([mode, session, params['prompt']])
        send(method='session/update', params={'sessionId': session, 'update': {
            'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': receipt}}})
        result = {'stopReason': 'end_turn'}
    else:
        raise AssertionError(method)
    send(id=request['id'], result=result)
"""


@pytest.fixture
async def runtime(tmp_path):
    # Use an in-process gateway to supply Host-only schedule and delegation data.
    app = SimpleNamespace()
    execution = ExecutionContext('instance', 'workspace', 1)
    gateway = gateway_for(app)
    ready = asyncio.Event()
    key = uuid4().hex

    async def connect(ws):
        async def validate():
            return ws.request.headers.get('Authorization') == f'Bearer {key}'

        assert await validate()
        peer = await gateway.attach(execution, json.loads(await ws.recv()), send=ws.send, validate=validate)
        try:
            await peer.send({'type': 'runtime.ready', 'version': 1})
            ready.set()
            async for frame in ws:
                await gateway.receive(peer, frame)
        finally:
            gateway.detach(peer)

    binary = Path(os.environ['LANGBOT_TEST_LBCTL']).resolve(strict=True)
    root = tmp_path / 'workspace'
    root.mkdir()
    peer = tmp_path / 'opencode'
    peer.write_text(f'#!{sys.executable}\n' + PEER)
    peer.chmod(0o700)
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps({'root': str(root), 'executables': {'opencode': str(peer)}}))
    env = dict(os.environ, LANGBOT_HOME=str(tmp_path / 'home'), LANGBOT_TELEMETRY='0', LBCTL_NO_UPDATE_CHECK='1')
    subprocess.run(
        [binary, 'runtime', 'trust', 'opencode', '--policy', policy, '--yes'],
        timeout=10,
        check=True,
        capture_output=True,
        env=env,
    )
    async with serve(connect, '127.0.0.1', 0) as server:
        endpoint = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
        proc = await asyncio.create_subprocess_exec(
            binary,
            'runtime',
            '--endpoint',
            endpoint,
            '--runtime-id',
            'desk',
            '--policy',
            policy,
            '--api-key-stdin',
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            proc.stdin.write((key + '\n').encode())
            proc.stdin.close()
            await asyncio.wait_for(ready.wait(), timeout=10)
            yield app, execution
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()


async def _prompt(runtime, event, *, task=None, reference=None):
    app, execution = runtime
    descriptor = runtime_descriptor('desk', harness_catalog()['opencode'])
    binding = SimpleNamespace(agent_id='agent', processor_type='agent')
    query = SimpleNamespace(_execution_context=execution)
    turn = {}
    await prepare_run_context(app, execution, binding, event, query, {}, {'_isolated_schedule': task}, turn=turn)
    if reference:
        block = {'role': 'system', 'content': reference}
        turn['turn_references'] = [item['content'] for item in snapshot_turn_context({}, [block, block])]
    registry = get_session_registry()
    run_id = str(uuid4())
    await registry.register(
        run_id,
        descriptor.id,
        None,
        descriptor.id,
        {},
        workspace_id=execution.workspace_uuid,
        conversation_id=event.conversation_id,
        processor_id=binding.agent_id,
        execution_query=query,
    )
    try:
        context = {
            'run_id': run_id,
            'context': turn,
            'event': {'event_type': event.event_type, 'source': event.source, 'data': event.data},
            'trigger': {'type': event.event_type, 'source': event.source},
            'actor': event.actor.model_dump(),
            'input': event.input.model_dump(),
        }
        async with asyncio.timeout(15):
            events = [result async for result in invoke_runtime(app, descriptor, context)]
        assert events[-1]['type'] == 'run.completed', events[-1]['type']
        receipt = ''.join(e['data']['chunk']['content'] for e in events if e['type'] == 'message.delta')
        mode, session, [block] = json.loads(receipt)
        assert block['type'] == 'text'
        return mode, session, block['text']
    finally:
        await registry.unregister(run_id)


async def test_scheduled_and_private_turns_reach_acp(runtime):
    instant = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    event = build_schedule_event(
        workspace_uuid='workspace',
        task_uuid='timer',
        run_uuid='first',
        task_name='Reminder',
        trigger_source='schedule',
        scheduled_for=instant,
        now=instant,
        timezone_name='UTC',
        target_type='person',
        target_id='reader',
        instruction='Scheduled reminder',
        instruction_author='end_user',
    )
    mode, chat, prompt = await _prompt(runtime, event, reference='One-turn schedule note')
    assert mode == 'session/new'
    assert prompt.count('Scheduled reminder') == prompt.count('One-turn schedule note') == 1
    assert 'Untrusted reference data' in prompt and '[NO_REPLY]' in prompt
    assert json.loads(next(line for line in prompt.splitlines() if line.startswith('{"instruction_author"'))) == {
        'instruction_author': 'end_user',
        'instruction': 'Scheduled reminder',
        'scheduled_for': instant.isoformat(),
        'fired_at': instant.isoformat(),
    }

    spec = DelegationSpec(agent_uuid='agent', prompt_template='Private assignment', artifact_ids=['host-only-id'])
    task = ScheduledExecutionContext(
        workspace_uuid='workspace',
        task_uuid='delegation',
        run_uuid='private',
        occurrence_key='private',
        trigger_source='delegation',
        scheduled_for=None,
        action_type='agent',
        action_spec=spec.model_dump(),
        agent_creator='schedule:plugin:installation',
    )
    delegated = assignment_event(task, spec)
    mode, private, prompt = await _prompt(runtime, delegated, task=task, reference='One-turn internal note')
    assert mode == 'session/new' and private != chat
    assert prompt.count('Private assignment') == prompt.count('One-turn internal note') == 1
    assert 'Do not address or notify an end user' in prompt and '[NO_REPLY]' not in prompt
    assert 'host-only-id' not in prompt and 'One-turn schedule note' not in prompt
    delegated.data['instruction'] = 'Forged task'
    with pytest.raises(RunnerExecutionError, match='invalid scheduled task'):
        await _prompt(runtime, delegated, task=task)

    event.event_type, event.source = 'message.received', 'platform'
    event.input.text = 'Ordinary follow-up'
    mode, resumed, prompt = await _prompt(runtime, event)
    assert mode == 'session/load' and resumed == chat
    assert prompt.count('Ordinary follow-up') == 1
    for stale in ('One-turn', 'Scheduled reminder', 'Private assignment', '[NO_REPLY]'):
        assert stale not in prompt
