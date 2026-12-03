"""Every workflow run is reported in exactly one execution chain (LANG-805)."""

from __future__ import annotations

import asyncio
import contextvars
from importlib import import_module
from types import SimpleNamespace

import pytest

from test_pipeline_lane import CONTEXT, build_counters, stop_counters


async def run(ap, body, *, outer=None, **kwargs):
    service_module = import_module('langbot.pkg.api.http.service.workflow')
    execution = import_module('langbot.pkg.telemetry.execution')
    service = service_module.WorkflowService(ap)

    async def execute(context, workflow_uuid, *, execution_uuid, **_):
        return await body(service_module, execution, execution_uuid)

    service._execute = execute

    async def call():
        coroutine = service.execute_workflow(CONTEXT, 'wf', session_id='s', **kwargs)
        if outer is None:
            return await coroutine
        with execution.ingress(ap, 'completed', CONTEXT, outer):
            return await coroutine

    return await asyncio.create_task(call(), context=contextvars.Context())


async def agent_step(service_module, execution, execution_uuid):
    ap = agent_step.ap
    execution.record(ap, CONTEXT, family='runner', operation='execute', mode='agent', runner='r', outcome='success')
    return execution_uuid, None


def split(counters):
    nodes = sorted((r for r in counters.records if r['event_type'] == 'execution_node'), key=lambda r: r['seq'])
    return nodes, [r for r in counters.records if r['event_type'] == 'execution_chain']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'trigger,event,origin,debug',
    [
        ('schedule', 'schedule.triggered', 'platform', False),
        ('webhook', 'webhook.received', 'api', False),
        ('test', 'message.received', 'webui', True),
    ],
)
async def test_run_without_a_platform_event_opens_its_own_chain(trigger, event, origin, debug):
    counters, ap = build_counters()
    agent_step.ap = ap
    execution_uuid, _ = await run(ap, agent_step, trigger_type=trigger)
    nodes, chains = split(counters)
    assert len(chains) == 1
    chain = chains[0]
    assert (chain['event_id'], chain['origin'], chain['debug'], chain['outcome']) == (
        execution_uuid,
        origin,
        debug,
        'success',
    )
    assert [(n['family'], n['operation'], n['mode']) for n in nodes] == [
        ('platform_event', event, 'none'),
        ('runner', 'execute', 'workflow'),
        ('runner', 'execute', 'agent'),
    ]
    # The Agent step hangs under the workflow, the workflow under the event.
    assert nodes[0]['root'] and nodes[0]['synthetic']
    assert [n['parent_node_id'] for n in nodes[1:]] == [nodes[0]['node_id'], nodes[1]['node_id']]
    await stop_counters(counters)


@pytest.mark.asyncio
async def test_run_inside_a_platform_event_joins_that_chain():
    counters, ap = build_counters()
    agent_step.ap = ap
    await run(ap, agent_step, trigger_type='message', outer='platform:1')
    nodes, chains = split(counters)
    assert [chain['event_id'] for chain in chains] == ['platform:1']
    assert [n['mode'] for n in nodes] == ['workflow', 'agent']
    await stop_counters(counters)


@pytest.mark.asyncio
async def test_failed_and_cancelled_runs_are_reported_as_such():
    counters, ap = build_counters()

    async def fail(service_module, execution, execution_uuid):
        raise service_module.WorkflowExecutionFailedError(execution_uuid, 'step broke')

    with pytest.raises(Exception, match='step broke'):
        await run(ap, fail, trigger_type='schedule')
    nodes, chains = split(counters)
    assert (nodes[-1]['outcome'], nodes[-1]['error']) == ('failed', 'step broke')
    assert (chains[0]['outcome'], chains[0]['error']) == ('failed', 'step broke')
    counters.records.clear()

    async def cancel(*_):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run(ap, cancel, trigger_type='schedule')
    nodes, chains = split(counters)
    assert nodes[-1]['outcome'] == chains[0]['outcome'] == 'cancelled'
    await stop_counters(counters)


@pytest.mark.asyncio
async def test_run_works_without_telemetry():
    async def body(_service, _execution, execution_uuid):
        return execution_uuid, None

    assert (await run(SimpleNamespace(), body, trigger_type='schedule'))[0]


@pytest.mark.asyncio
async def test_real_scheduled_run_reports_its_chain(tmp_path, monkeypatch):
    import logging

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    from langbot.pkg.api.http.context import ExecutionContext, PrincipalContext, PrincipalType
    from langbot.pkg.entity.persistence.base import Base
    from langbot.pkg.entity.persistence.workflow import Workflow
    from langbot.pkg.persistence.mgr import PersistenceManager
    from langbot.pkg.workflow.entities import MessageContext

    service_module = import_module('langbot.pkg.api.http.service.workflow')
    counters, ap = build_counters()
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "run.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        graph = {
            'nodes': [{'id': 's', 'type': 'start', 'name': '', 'config': {'type': 'schedule', 'cron': '0 9 * * *'}}],
            'edges': [],
        }
        await conn.execute(sa.insert(Workflow).values(uuid='wf', workspace_uuid='ws', name='Daily', graph=graph))
    ap.persistence_mgr = PersistenceManager(SimpleNamespace())
    ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    ap.logger = logging.getLogger(__name__)
    ap.instance_config = SimpleNamespace(data={})
    service = service_module.WorkflowService(ap)

    async def no_issues(*_):
        return []

    async def language(*_):
        return 'en_US'

    monkeypatch.setattr(service, 'validate_graph', no_issues)
    monkeypatch.setattr(service_module, 'get_workspace_language', language)
    context = ExecutionContext(
        instance_uuid='instance-1',
        workspace_uuid='ws',
        placement_generation=1,
        trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
    )
    execution_uuid, _ = await service.execute_workflow(
        context,
        'wf',
        trigger_type='schedule',
        message_context=MessageContext(message_id='', message_content='', sender_id='', platform='schedule'),
        session_id='schedule',
    )
    nodes, chains = split(counters)
    assert [chain['event_id'] for chain in chains] == [execution_uuid]
    assert chains[0]['outcome'] == 'success', chains[0]['error']
    assert [n['operation'] for n in nodes] == ['schedule.triggered', 'execute']
    assert [r['status'] for r in [await service.get_execution('ws', 'wf', execution_uuid)]] == ['completed']
    await stop_counters(counters)
    await engine.dispose()
