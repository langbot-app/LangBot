"""An authenticated API caller and a live workflow invoke the same private dispatch ledger."""
# ruff: noqa: F811

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.workflow.agents import submit_agent
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.integration.storage.test_artifacts import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_event_handoff import isolated_state  # noqa: F401
from tests.unit_tests.agent import test_orchestrator_integration as fixtures


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures('isolated_state')]


async def test_distinct_host_entrypoints_replay_only_their_own_occurrence(artifact_replicas):
    case = artifact_replicas
    caller = case.context
    runner = fixtures.FakePluginConnector(results=[{'type': 'run.completed', 'data': {'finish_reason': 'stop'}}])
    host = fixtures.FakeApplication(runner, case.a.engine)
    host.persistence_mgr = case.a.app.persistence_mgr
    host.artifact_service = case.a.app.artifact_service
    host.agent_service = AgentService(host)
    registry = SimpleNamespace(get=AsyncMock(return_value=fixtures.make_descriptor()))
    host.agent_run_orchestrator = AgentRunOrchestrator(host, registry)
    bridge = host.agent_run_orchestrator.handoffs
    config = {'runner': {'id': fixtures.RUNNER_ID}, 'runner_config': {fixtures.RUNNER_ID: {}}}
    async with host.persistence_mgr.tenant_uow(caller.workspace_uuid) as uow:
        await uow.execute(
            sa.insert(Agent).values(uuid='report', name='Report', workspace_uuid=caller.workspace_uuid, config=config)
        )
    key = (await host.artifact_service.create(caller, 'input.txt', b'report'))['id']
    payload = dict(text='Summarize', artifact_ids=[key])
    submit = host.agent_service.submit_event
    with pytest.raises(ValueError):
        await submit(caller, 'report', 'api-1', {**payload, 'source': 'workflow', 'actor': 'admin'})
    api = await submit(caller, 'report', 'api-1', payload)
    assert await submit(caller, 'report', 'api-1', payload) == api

    execution = ExecutionContext.from_request(caller, query_uuid='query')
    runtime = WorkflowRuntime(execution, workflow_uuid='flow', run_id='execution')

    async def step(current, occurrence='loop:1'):
        return await submit_agent(host, current, caller, occurrence_id=occurrence, processor_id='report', **payload)

    for changed in (replace(runtime, test=True), replace(runtime, simulate=True)):
        with pytest.raises(PermissionError):
            await step(changed)
    for change in ({'workspace_uuid': 'foreign'}, {'placement_generation': 999}, {'trigger_principal': None}):
        with pytest.raises(PermissionError):
            await step(replace(runtime, execution_context=replace(execution, **change)))
    with pytest.raises(ValueError):
        await step(runtime, '')
    first = await step(runtime)
    assert await step(replace(runtime)) == first
    second = await step(runtime, 'loop:2')
    assert len({row['run_id'] for row in (api, first, second)}) == 3
    for row, source in ((api, 'api'), (first, 'workflow'), (second, 'workflow')):
        handoff = (await bridge.store.get_run_authorization(row['run_id']))['handoff']
        assert handoff['request'] == dict(payload, source=source)
    for _ in range(3):
        assert await bridge.process_next(case.a.context)
    for request in ('api-1', first['request_id'], second['request_id']):
        assert (await bridge.receipt(caller, request))['status'] == 'completed'
    assert not await bridge.process_next(case.a.context)
    assert len(runner.calls) == 3
