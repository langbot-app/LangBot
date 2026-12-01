"""Regression coverage for the Agent and management Assistant service boundaries."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service import assistant_disclosure
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.api.http.service.assistant import AssistantError
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.unit_tests.api.service.test_agent_service import _make_app
from tests.unit_tests.api.service.test_command_processor_service import DRAW_SCHEMA, manifest
from tests.unit_tests.api.test_management_assistant import context, proposal

pytest_plugins = ['tests.unit_tests.api.test_management_assistant']

RUNNER = 'plugin:author/example/default'
CREDENTIAL = 'unit-test-credential'


@pytest.fixture
async def agents():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as connection:
        await connection.run_sync(Agent.__table__.create)

    async def execute(statement):
        async with engine.begin() as connection:
            return await connection.execute(statement)

    app = _make_app()
    app.persistence_mgr.execute_async = execute
    app.plugin_connector = SimpleNamespace(require_workspace_context=AsyncMock(), list_commands=AsyncMock())
    try:
        yield AgentService(app)
    finally:
        await engine.dispose()


async def test_agent_config_round_trip_and_workspace_ownership(agents):
    owner = context()
    foreign = context(workspace='other')
    data = {
        'workspace_uuid': foreign.workspace_uuid,
        'config': {
            'runner': {'id': RUNNER},
            'runner_config': {RUNNER: {'api_key': CREDENTIAL, 'auth-header': 'Bearer ' + CREDENTIAL, 'limit': 4}},
        },
    }
    created = await agents.create_agent(owner, data)
    agent_id = created['uuid']
    agents.ap.runner_registry.get.assert_awaited_once_with(owner, RUNNER)

    viewer = context(manage=False)
    visible = await agents.get_agent(viewer, agent_id)
    assert visible['workspace_uuid'] == owner.workspace_uuid
    assert visible['config']['runner_config'][RUNNER] == {'api_key': '***', 'auth-header': '***', 'limit': 4}
    assert await agents.get_agent(foreign, agent_id) is None
    assert await agents.get_agents(foreign) == []
    with pytest.raises(ValueError, match='not found'):
        await agents.update_agent(foreign, agent_id, {'name': 'foreign edit'})
    with pytest.raises(WorkspaceNotFoundError, match='not found'):
        await agents.delete_agent(foreign, agent_id)
    with pytest.raises(ValueError, match='not found'):
        await agents.debug_agent(foreign, agent_id, {})

    config = visible['config']
    config['runner_config'][RUNNER]['limit'] = 8
    await agents.update_agent(owner, agent_id, {'workspace_uuid': 'other', 'config': config})
    saved = await agents.get_agent(ExecutionContext.from_request(owner), agent_id)
    assert saved['config']['runner_config'][RUNNER] == {
        'api_key': CREDENTIAL,
        'auth-header': 'Bearer ' + CREDENTIAL,
        'limit': 8,
    }
    with pytest.raises(ValueError, match='Masked secret'):
        await agents.create_agent(owner, {'config': config})


async def test_command_discovery_and_debug_bind_the_requested_workspace(agents):
    ctx = context()
    other = context(workspace='other')
    selected = other

    async def select_workspace(request):
        nonlocal selected
        selected = request

    async def list_commands(bound_plugins=None):
        commands = {'workspace-a': 'draw', 'other': 'translate'}
        owner = bound_plugins[0] if bound_plugins else 'author/example'
        return [manifest(owner, commands[selected.workspace_uuid], DRAW_SCHEMA)]

    connector = agents.ap.plugin_connector
    connector.require_workspace_context.side_effect = select_workspace
    connector.list_commands.side_effect = list_commands
    catalog = await agents._list_command_processor_components(ctx)
    assert [cmd['name'] for cmd in catalog[0]['commands']] == ['draw']

    selected = other
    data = {'kind': 'command_processor', 'plugin_id': 'author/example', 'parameters': {'draw': {'api_key': CREDENTIAL}}}
    agent_id = (await agents.create_agent(ctx, data))['uuid']
    visible = await agents.get_agent(ctx, agent_id)
    assert visible['config']['command_config']['draw']['api_key'] == '***'
    await agents.update_agent(ctx, agent_id, {'config': visible['config']})
    saved = await agents.get_agent(ExecutionContext.from_request(ctx), agent_id)
    assert saved['config']['command_config']['draw']['api_key'] == CREDENTIAL
    with pytest.raises(ValueError, match='Masked secret'):
        await agents.update_agent(
            ctx, agent_id, {'component_ref': 'plugin:another/plugin', 'config': visible['config']}
        )

    with pytest.raises(ValueError, match='Required command parameter'):
        await agents.update_agent(ctx, agent_id, {'component_ref': 'plugin:another/plugin'})

    selected = other
    with pytest.raises(ValueError, match='Command not found'):
        await agents.debug_agent(ctx, agent_id, {'text': 'translate'})

    agents._debug_command_processor = AsyncMock(return_value={'status': 'completed'})
    await agents.debug_agent(ctx, agent_id, {'text': 'draw'})
    caller, processor, _ = agents._debug_command_processor.await_args.args
    assert caller is ctx and processor['config']['command_config']['draw']['api_key'] == CREDENTIAL


@pytest.mark.parametrize('patterns', [None, 'message.received', {}, [1]])
async def test_invalid_event_scope_never_becomes_a_wildcard(agents, patterns):
    ctx = context()
    data = {'config': {'runner': {'id': ''}, 'runner_config': {}}, 'supported_event_patterns': []}
    agent_id = (await agents.create_agent(ctx, data))['uuid']
    with pytest.raises(ValueError, match='supported_event_patterns'):
        await agents.create_agent(ctx, {**data, 'supported_event_patterns': patterns})
    with pytest.raises(ValueError, match='supported_event_patterns'):
        await agents.update_agent(ctx, agent_id, {'supported_event_patterns': patterns})
    assert [item['supported_event_patterns'] for item in await agents.get_agents(ctx)] == [[]]


async def test_malformed_bodies_fail_before_dispatch():
    service = AgentService(SimpleNamespace())
    ctx = context()
    with pytest.raises(ValueError, match='object'):
        await service.create_agent(ctx, [])
    with pytest.raises(ValueError, match='object'):
        await service.update_agent(ctx, 'agent', [])
    with pytest.raises(ValueError, match='object'):
        await service.debug_agent(ctx, 'agent', [])
    with pytest.raises(ValueError, match='kind'):
        await service.create_agent(ctx, {'kind': {'unexpected': True}})


async def test_empty_array_debug_request_returns_http_400():
    from tests.unit_tests.api.test_agents_controller import _create_test_client

    client = await _create_test_client(AgentService(SimpleNamespace()))
    response = await client.post(
        '/api/v1/agents/example/debug', json=[], headers={'Authorization': 'Bearer test-token'}
    )
    assert response.status_code == 400
    assert (await response.get_json())['msg'] == 'Expected a JSON object'


@pytest.mark.parametrize('encoded', [False, True])
async def test_approval_history_and_live_phase_hide_secrets_but_execute_original(assistant, encoded):
    service, app, provider = assistant
    ctx = context()
    call = proposal()
    payload = {'pipeline_data': {'name': 'Demo', 'credentials': {'password': CREDENTIAL}}}
    call.tool_calls[0].function.arguments = json.dumps(
        {'operation_id': 'pipeline.create', 'arguments': json.dumps(payload) if encoded else payload}
    )
    provider.invoke_llm.side_effect = [call]
    cid = (await service.create(ctx))['uuid']
    pending = await service.turn(ctx, cid, 0, text='Create a draft')
    view = service.public_view(pending)
    assert view['status'] == 'approval'
    assert CREDENTIAL not in json.dumps(view)
    assert view['pending'][0]['operation']['id'] == 'pipeline.create'
    for stranger in (context(account='other'), context(workspace='other')):
        with pytest.raises(AssistantError, match='conversation_not_found'):
            await service.progress(stranger, cid)
        with pytest.raises(AssistantError, match='conversation_not_found'):
            await service.turn(stranger, cid, 1, approved=True)
    app.pipeline_service.create_pipeline.assert_not_awaited()

    async def stream(**kwargs):
        from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

        yield MessageChunk(role='assistant', content='Done', is_final=True)

    provider.invoke_llm_stream = stream
    emit = AsyncMock()
    done = await service.turn(ctx, cid, 1, approved=True, on_event=emit)
    assert done['status'] == 'ready'
    assert app.pipeline_service.create_pipeline.await_args.kwargs['pipeline_data'] == payload['pipeline_data']
    frames = [args.args[0] for args in emit.await_args_list]
    tool = next(frame['data']['tool'] for frame in frames if frame['data'].get('phase') == 'tool')
    public = service.public_view(done)
    history = next(message['tool'] for message in public['messages'] if message['role'] == 'tool')
    assert history['arguments'] == tool['arguments'] == view['pending'][0]['arguments']
    arguments = tool['arguments']['arguments']
    if encoded:
        arguments = json.loads(arguments)
    assert arguments['pipeline_data'] == {'name': 'Demo', 'credentials': {'password': '***'}}
    assert CREDENTIAL not in json.dumps([frames, public])


async def test_invalid_batch_cannot_leave_an_empty_approval(assistant):
    service, app, provider = assistant
    draft = proposal()
    invalid = draft.tool_calls[0].model_copy(deep=True)
    invalid.id = 'invalid'
    invalid.function.arguments = '{"password":"private-malformed-value"'
    draft.tool_calls.append(invalid)
    provider.invoke_llm.side_effect = [draft, proposal()]
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    saved = await service.turn(ctx, cid, 0, text='Create a draft')
    view = service.public_view(saved)
    assert view['status'] == 'approval'
    assert [item['operation']['id'] for item in view['pending']] == ['pipeline.create']
    assert 'private-malformed-value' not in json.dumps(view)
    app.pipeline_service.create_pipeline.assert_not_awaited()


async def test_catalog_suppresses_secret_defaults_and_options(monkeypatch):
    fields = [
        {'name': 'custom', 'type': 'secret', 'default': CREDENTIAL},
        {'name': 'apiKey', 'type': 'select', 'options': [{'name': CREDENTIAL}]},
        {'name': 'mode', 'type': 'select', 'options': [{'name': 'local'}], 'default': 'local'},
    ]
    result = {'ok': True, 'result': {'runner_config': {'stages': [{'config': fields}]}}}
    monkeypatch.setattr(assistant_disclosure, 'granted_call', AsyncMock(return_value=result))
    response = await assistant_disclosure.workspace_call(None, context(), operation_id='agent.metadata')
    public = response['result']['runner_config']['stages'][0]['config']
    assert CREDENTIAL not in json.dumps(response)
    assert [field['name'] for field in public] == ['custom', 'apiKey', 'mode']
    assert public[-1]['default'] == 'local' and public[-1]['options'] == ['local']


async def test_failure_logs_and_background_cleanup(assistant, caplog):
    service, app, provider = assistant
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    provider.invoke_llm.side_effect = ValueError(CREDENTIAL)
    failed = await service.turn(ctx, cid, 0, text='Start')
    assert failed['error'] == 'turn_failed'

    app.persistence_mgr.tenant_scope = Mock(side_effect=RuntimeError(CREDENTIAL))
    queue = service.start_run(ctx, cid, SimpleNamespace(revision=1))
    await service._runs[cid]['task']
    assert queue.get_nowait() == {'kind': 'error', 'code': 'turn_failed'}
    assert cid not in service._runs
    assert 'ValueError' in caplog.text and 'RuntimeError' in caplog.text
    assert CREDENTIAL not in caplog.text


async def test_agent_catalog_failure_diagnostics_exclude_exception_payload(caplog):
    app = _make_app()
    app.logger = logging.getLogger(__name__)
    app.persistence_mgr.execute_async.return_value = []
    app.tool_mgr = SimpleNamespace(get_resolved_tool_catalog=AsyncMock(side_effect=RuntimeError(CREDENTIAL)))
    app.plugin_connector = SimpleNamespace(require_workspace_context=AsyncMock(side_effect=RuntimeError(CREDENTIAL)))
    app.runner_registry.list_runners.side_effect = [[], RuntimeError(CREDENTIAL)]
    service = AgentService(app)
    ctx = context()
    metadata = await service.get_agent_metadata(ctx)
    assert metadata['host_tools'] is None and metadata['command_processors'] == []
    assert (await service._get_default_agent_config(ctx))['runner']['id'] == ''
    assert len([record for record in caplog.records if record.name == __name__]) == 3
    assert CREDENTIAL not in caplog.text
