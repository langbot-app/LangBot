"""Workflow steps reach LangBot only through the Execution and Application APIs."""

import base64
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.application import workflow_operations
from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.application.execution import EXECUTION_OPERATIONS, ExecutionAPI
from langbot.pkg.api.application.workflow_catalog import EXECUTION, step_operations
from langbot.pkg.api.context import ExecutionContext, PrincipalType
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.entity.persistence.monitoring import MonitoringLLMCall
from langbot.pkg.workflow import access
from langbot.pkg.workflow.agents import tool_parameters
from langbot.pkg.workflow.memory import RunMemory
from langbot.pkg.workflow.runtime import WorkflowRuntime
from langbot.pkg.workflow.steps import run_step

from tests.unit_tests.workflow.test_service import request_context

CONTEXT = ExecutionContext(instance_uuid='i', workspace_uuid='w', placement_generation=1, bot_uuid='b')


async def step(kind, config, ap, runtime):
    return (
        await run_step(kind, config, {'text': 'hi'}, ap=ap, runtime=runtime, memory={}, save_memory=None, history=[])
    )[0]


def bound(ap=None, **values):
    runtime = WorkflowRuntime(CONTEXT, workflow_uuid='wf', run_id='run', **values)
    workflow_operations.bind(ap, runtime)
    return runtime


def test_the_plugin_catalog_is_unchanged_and_shared_ids_stay_the_same():
    api = ExecutionAPI(None)
    plugin_ids = {item['id'] for item in api.catalog()}
    assert len(plugin_ids) == len(EXECUTION_OPERATIONS)
    assert not any(item['scope'] == 'workflow' for item in api.catalog())
    for item in api.workflow_catalog():
        assert (item['scope'] == 'workflow') == (item['id'] not in plugin_ids)
    ids = {item['id'].removeprefix('execution.') for item in api.workflow_catalog()}
    assert set(EXECUTION) <= ids
    # Runner internals are not for workflows.
    assert not ids & {'run_claim', 'steering_pull', 'set_query_var', 'runtime_register'}


async def test_unknown_operations_and_invalid_input_are_refused():
    runtime = bound(SimpleNamespace())
    with pytest.raises(ApplicationAPIException) as error:
        await runtime.api('run_claim', {}, {})
    assert error.value.error.status_code == 404
    with pytest.raises(ApplicationAPIException, match='Invalid fields: key'):
        await runtime.api('get_binary_storage', {'key': ''}, {})
    with pytest.raises(ApplicationAPIException, match='Invalid fields: workspace_uuid'):
        await runtime.api('get_bots', {'workspace_uuid': 'other'}, {})


async def test_a_stale_placement_or_foreign_instance_cannot_use_it(monkeypatch):
    monkeypatch.undo()
    entered = []

    @contextlib.asynccontextmanager
    async def tenant(workspace):
        entered.append(workspace)
        yield

    get = AsyncMock(return_value=SimpleNamespace(instance_uuid='other'))
    ap = SimpleNamespace(
        workspace_service=SimpleNamespace(get_execution_binding=get),
        persistence_mgr=SimpleNamespace(tenant_scope=tenant),
    )
    with pytest.raises(ApplicationAPIException, match='different instance'):
        await bound(ap).api('get_langbot_version', {}, {})
    assert entered == []
    get.return_value = SimpleNamespace(instance_uuid='i')
    assert (await bound(ap).api('get_langbot_version', {}, {}))['version']
    get.assert_awaited_with('w', expected_generation=1)
    assert entered == ['w']


async def test_an_unbound_run_reaches_nothing(monkeypatch):
    monkeypatch.undo()
    with pytest.raises(RuntimeError, match='not bound'):
        await access.invoke(None, SimpleNamespace(), 'get_bots')


@pytest.mark.parametrize(
    ('usage', 'counts'),
    [
        ({'total_tokens': 8, 'other': 'provider metadata'}, (0, 0, 8)),
        ({'prompt_tokens': 2, 'completion_tokens': 3, 'total_tokens': 11}, (2, 3, 11)),
        ({'prompt_tokens': 2, 'completion_tokens': 3}, (2, 3, 5)),
        (None, (0, 0, 0)),
    ],
)
async def test_workflow_monitoring_preserves_provider_total_and_falls_back_to_components(usage, counts):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(MonitoringLLMCall.__table__.create)
            ap = SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=conn.execute))
            ap.monitoring_service = MonitoringService(ap)
            context = workflow_operations.run_context(bound(ap), {})
            await workflow_operations._record_llm_calls(
                ap, context, [{'model': 'chat', 'status': 'success', 'usage': usage}]
            )
            row = (await conn.execute(sa.select(MonitoringLLMCall))).one()
            assert (row.input_tokens, row.output_tokens, row.total_tokens) == counts
            assert (row.pipeline_id, row.details['workflow_run']) == ('wf', 'run')
            assert 'other' not in row.details.get('usage', {})
    finally:
        await engine.dispose()


async def test_storage_is_shared_with_plugins_or_private_to_the_workflow(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "s.db"}')
    async with engine.begin() as conn:
        await conn.execute(sa.text('CREATE TABLE workspaces (uuid VARCHAR(36) PRIMARY KEY)'))
        await conn.run_sync(BinaryStorage.__table__.create)

        ap = SimpleNamespace(
            instance_config=SimpleNamespace(data={}),
            persistence_mgr=SimpleNamespace(execute_async=conn.execute, get_db_engine=lambda: engine),
        )
        # The canonical storage key is what plugins use.
        ap.persistence_mgr.db = SimpleNamespace(name='sqlite')
        runtime = bound(ap)
        await runtime.api('set_binary_storage', {'key': 'greeting', 'value': '你好'}, {})
        await runtime.api('set_binary_storage', {'owner_type': 'workflow', 'key': 'greeting', 'value': 'mine'}, {})
        found = await runtime.api('get_binary_storage', {'key': 'greeting'}, {})
        assert found == {'value': '你好', 'found': True, 'value_base64': base64.b64encode('你好'.encode()).decode()}
        own = await runtime.api('get_binary_storage', {'owner_type': 'workflow', 'key': 'greeting'}, {})
        assert own['value'] == 'mine'
        rows = (await conn.execute(sa.select(BinaryStorage.owner_type, BinaryStorage.owner))).all()
        assert sorted(tuple(row) for row in rows) == [('workflow', 'wf'), ('workspace', 'w')]
        assert await runtime.api('get_binary_storage_keys', {}, {}) == {'keys': ['greeting']}
        await runtime.api('delete_binary_storage', {'key': 'greeting'}, {})
        gone = await runtime.api('get_binary_storage', {'key': 'greeting'}, {})
        assert gone['found'] is False and gone['value'] is None
        with pytest.raises(ApplicationAPIException):
            await runtime.api('get_binary_storage', {'owner_type': 'plugin', 'key': 'greeting'}, {})
    await engine.dispose()


async def test_memory_is_the_state_of_the_run():
    runtime = bound()
    runtime.state = RunMemory(None, 'w', 'wf', 'p', 'u', None, test=True)
    await runtime.api('state_set', {'scope': 'user', 'key': 'a.b', 'value': 1}, {})
    updated = await runtime.api(
        'state_update', {'scope': 'user', 'items': [{'key': 'a.b', 'op': 'increment', 'value': 2}]}, {}
    )
    assert updated == {'values': {'a.b': 3}}
    assert await runtime.api('state_get', {'scope': 'user', 'key': 'a.b'}, {}) == {'value': 3}
    assert (await runtime.api('state_list', {'scope': 'user'}, {}))['keys'] == ['a']
    await runtime.api('state_delete', {'scope': 'user', 'key': 'a'}, {})
    assert await runtime.api('state_get', {'scope': 'user', 'key': 'a.b'}, {}) == {'value': None}
    with pytest.raises(ValueError, match='No group memory'):
        await runtime.api('state_get', {'scope': 'group', 'key': 'a'}, {})


def operation_app(result=None):
    ap = SimpleNamespace(
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='i', placement_generation=1))
        ),
    )
    ap.application_api = ApplicationAPI(ap)
    ap.application_api.execute = AsyncMock(return_value=result or [])
    return ap


async def test_workspace_operations_run_as_this_workflow_with_its_grants_only():
    ap = operation_app()
    graph = {'nodes': [{'id': 'o', 'type': 'operation', 'config': {'operation': 'pipeline.list'}}]}
    runtime = WorkflowRuntime(CONTEXT, workflow_uuid='wf', run_id='run', user_id='u1')
    runtime.operations = access.workspace_operations(graph)
    runtime.step_operations = lambda: step_operations(ap)
    await step('operation', {'operation': 'pipeline.list', 'params': {}}, ap, runtime)
    name, context, _ = ap.application_api.execute.await_args.args
    assert name == 'pipeline.list' and context.workspace_uuid == 'w'
    assert context.principal.principal_type == PrincipalType.PROCESSOR
    assert (context.principal.processor_kind, context.principal.processor_uuid) == ('workflow', 'wf')
    assert context.principal.trigger_actor == 'u1'
    assert context.allowed_operation_ids == {'pipeline.list'}

    runtime.operations = frozenset()
    with pytest.raises(ValueError, match='may not use'):
        await step('operation', {'operation': 'pipeline.list', 'params': {}}, ap, runtime)


async def test_test_runs_do_not_change_anything():
    ap = operation_app()
    runtime = WorkflowRuntime(CONTEXT, simulate=True, operations=frozenset({'pipeline.delete'}))
    runtime.step_operations = lambda: step_operations(ap)
    result = await step('operation', {'operation': 'pipeline.delete', 'params': {'pipeline_uuid': 'p'}}, ap, runtime)
    assert result['simulated'] is True
    ap.application_api.execute.assert_not_awaited()


async def test_operations_that_start_workflows_stop_before_they_loop_forever():
    ap = operation_app()
    runtime = WorkflowRuntime(CONTEXT, operations=frozenset({'workflow.test'}), depth=8)
    runtime.step_operations = lambda: step_operations(ap)
    with pytest.raises(ValueError, match='levels deep'):
        await step(
            'operation', {'operation': 'workflow.test', 'params': {'workflow_uuid': 'x', 'text': 'y'}}, ap, runtime
        )
    assert workflow_operations.depth.get() == 0


def test_operations_count_in_steps_and_in_agents():
    graph = {
        'nodes': [
            {'id': 'a', 'type': 'operation', 'config': {'operation': 'bot.list'}},
            {'id': 'b', 'type': 'operation', 'config': {'operation': 'execution.get_bots'}},
            {'id': 'c', 'type': 'agent', 'config': {'agent': {'allowed_workspace_operations': ['pipeline.list']}}},
            {'id': 'd', 'type': 'agent', 'config': {'agent': None}},
        ]
    }
    assert access.workspace_operations(graph) == {'bot.list', 'pipeline.list'}
    assert access.workspace_operations(None) == frozenset()


def test_adding_an_operation_takes_its_permission():
    service = WorkflowService(SimpleNamespace())
    graph = {'nodes': [{'id': 'a', 'type': 'operation', 'config': {'operation': 'bot.delete'}}]}
    viewer = request_context(permissions=frozenset({'resource.view'}))
    with pytest.raises(ApplicationAPIException) as error:
        service.check_grants(viewer, None, graph)
    assert error.value.error.status_code == 403
    # Someone else granted it before; editing the rest is fine.
    service.check_grants(viewer, graph, graph)
    service.check_grants(viewer, graph, {'nodes': []})
    with pytest.raises(ApplicationAPIException):
        service.check_grants(SimpleNamespace(), None, graph)
    with pytest.raises(ApplicationAPIException):
        service.check_grants(
            viewer, None, {'nodes': [{'id': 'a', 'type': 'operation', 'config': {'operation': 'api_key.create'}}]}
        )


def test_the_step_offers_only_what_processors_may_call():
    rows = {item['id']: item for item in step_operations(SimpleNamespace())}
    assert 'pipeline.list' in rows and 'execution.get_binary_storage' in rows
    for hidden in ('execution.invoke_llm', 'workspace.sandbox.reset', 'bot.platform_api.call'):
        assert hidden not in rows
    assert rows['execution.invoke_embedding']['side_effect'] is False
    assert rows['execution.set_binary_storage']['side_effect'] is True


def test_parameters_follow_optional_types():
    schema = {
        'properties': {'n': {'anyOf': [{'type': 'null'}, {'type': 'integer'}]}, 'flag': {'type': 'boolean'}},
        'required': ['flag'],
    }
    assert tool_parameters(schema, {'n': '3', 'flag': 'yes'}) == {'n': 3, 'flag': True}
