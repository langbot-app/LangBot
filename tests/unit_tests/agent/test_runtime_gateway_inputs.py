"""Negotiate the attachment mode before sending any invocation data to a runtime."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.runtime_catalog import harness_catalog, runtime_descriptor
from langbot.pkg.agent.runner.runtime_gateway import RuntimeGateway
from langbot.pkg.agent.runner.runtime_invocation import _start
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.api.context import ExecutionContext


@pytest.mark.parametrize('model_selected', [False, True])
@pytest.mark.parametrize('on_demand,advertised', [(True, False), (True, True), (False, False), (False, True)])
async def test_runtime_requires_explicit_support_for_on_demand_inputs(on_demand, advertised, model_selected):
    execution = ExecutionContext('instance', 'workspace', 1)
    gateway = RuntimeGateway(SimpleNamespace())
    descriptor = runtime_descriptor('desk', harness_catalog()['codex'], runtime_options=model_selected)
    hello = {'type': 'runtime.hello', 'version': 1, 'runtime_id': 'desk', 'harnesses': ['codex']}
    if model_selected:
        hello['runtime_options'] = True
        hello['runtime_probe'] = True
    if advertised:
        hello['capabilities'] = ['input_on_demand']
    run_id = str(uuid4())
    registry = get_session_registry()
    await registry.register(
        run_id,
        descriptor.id,
        None,
        descriptor.id,
        {},
        workspace_id='workspace',
        available_apis={'input_attachments': True},
    )
    frames = []

    async def send(payload):
        frame = json.loads(payload)
        frames.append(frame)
        await gateway.receive(peer, json.dumps({'type': 'run.completed', 'run_id': run_id}))

    peer = await gateway.attach(execution, hello, send=send, validate=AsyncMock(return_value=True))
    try:
        context = {
            'config': {'on-demand-inputs': on_demand},
            'input': {
                'text': 'Analyze orders',
                'attachments': [{'ref': 'att-1', 'name': 'orders.xlsx', 'url': 'secret'}],
            },
        }
        if model_selected:
            context['config']['runtime-options'] = {'model': 'review'}
        request = _start(descriptor, context, await registry.get(run_id))
        stream = gateway.run(execution, 'desk', request, timeout=1)
        if on_demand and not advertised:
            with pytest.raises(RunnerExecutionError, match='on-demand'):
                await anext(stream)
            assert not frames
        else:
            assert [item['type'] async for item in stream] == ['run.completed']
            [start] = frames
            assert start['type'] == 'run.start'
            assert start.get('runtime_options') == ({'model': 'review'} if model_selected else None)
            assert start.get('input_mode') == ('on-demand' if on_demand else None)
            assert start['attachments'] == [{'ref': 'att-1', 'name': 'orders.xlsx'}]
        assert gateway.active_runs(execution, 'desk') == 0
    finally:
        gateway.detach(peer)
        await registry.unregister(run_id)
