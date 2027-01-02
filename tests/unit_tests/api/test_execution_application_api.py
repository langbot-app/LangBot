from __future__ import annotations

import asyncio
import contextlib
import contextvars
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.entities.io.context import ActionContext, InstallationBinding
from langbot_plugin.entities.io.resp import ActionResponse

from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.application.execution import ExecutionAPI, ExecutionAPIContext
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.entity.persistence.plugin import PluginSetting


@pytest.fixture
def host():
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=7,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest='a' * 64,
    )
    tenant = contextvars.ContextVar('execution_test_tenant', default=None)
    setting = PluginSetting(
        workspace_uuid=binding.workspace_uuid,
        installation_uuid=binding.installation_uuid,
        plugin_author='author-a',
        plugin_name='plugin-a',
        enabled=True,
        runtime_revision=binding.runtime_revision,
        artifact_digest=binding.artifact_digest,
    )

    class Persistence:
        execute_async = AsyncMock(return_value=Mock(first=Mock(return_value=(setting,))))

        @contextlib.asynccontextmanager
        async def tenant_scope(self, workspace):
            token = tenant.set(workspace)
            try:
                yield
            finally:
                tenant.reset(token)

    ap = SimpleNamespace(
        deployment=SimpleNamespace(mode='cloud'),
        persistence_mgr=Persistence(),
        logger=Mock(),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding)),
        instance_config=SimpleNamespace(data={}),
        tool_mgr=SimpleNamespace(
            get_resolved_tool_catalog=AsyncMock(
                return_value=[
                    {'name': 'tool', 'source': 'plugin', 'source_id': 'author-b/tool-plugin'},
                ]
            )
        ),
    )
    handler = RuntimeConnectionHandler(Mock(), AsyncMock(return_value=True), ap)
    handler.register_installation_binding(binding, plugin_author='author-a', plugin_name='plugin-a')
    ap.plugin_connector = SimpleNamespace(handler=handler, _runtime_handler=lambda: handler)
    return SimpleNamespace(
        ap=ap, handler=handler, binding=binding, setting=setting, api=ExecutionAPI(ap), tenant=tenant
    )


def run_session(host, **changes):
    result = {
        'run_id': 'run-a',
        'plugin_identity': 'author-a/plugin-a',
        'authorization': {
            'workspace_id': host.binding.workspace_uuid,
            'available_apis': {},
            'resources': {},
            'authorized_ids': {},
        },
    }
    result.update(changes)
    return result


def stub_run(monkeypatch, session):
    monkeypatch.setattr(get_session_registry(), 'get', AsyncMock(return_value=session))


def install_action(host, name, action):
    # The production constructor applies this wrapper after registration.
    host.handler.actions[name] = action
    host.handler._secure_plugin_actions()


@pytest.mark.asyncio
async def test_catalog_covers_all_core_business_actions_and_keeps_transport_internal(host):
    excluded = {'initialize_plugin_settings', 'get_plugin_settings'}
    expected = {name for name in host.handler.actions if not name.startswith('__') and name not in excluded}
    assert {op.action for op in host.api.operations()} == expected
    assert len(host.api.catalog()) == len(expected)
    for operation in host.api.catalog():
        assert operation['input_schema']['additionalProperties'] is False
        assert operation['output_schema']
    result = await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(host.binding))
    assert result['version']
    assert host.handler.current_action_context is None
    assert host.tenant.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'name', ['__ping', '__file_chunk', 'initialize_plugin_settings', 'get_plugin_settings', 'missing']
)
async def test_runtime_control_actions_are_not_exposed(host, name):
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(f'execution.{name}', ExecutionAPIContext(host.binding))
    assert exc.value.error.code == 'unknown_operation'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'payload',
    [
        {'run_id': None},
        {'run_id': 'another-run'},
        {'workspace_uuid': 'workspace-b'},
        {'caller_plugin_identity': 'other/plugin'},
        {'action_context': {}},
        {'placement_generation': 8},
    ],
)
async def test_payload_cannot_supply_authentication_fields(host, payload):
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(host.binding), payload)
    assert exc.value.error.code == 'invalid_input'
    assert host.handler.current_action_context is None


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('runtime_revision', 2), ('artifact_digest', 'b' * 64)])
async def test_stale_installation_is_rejected_before_business_dispatch(host, field, value):
    altered = host.binding.model_copy(update={field: value})
    business = AsyncMock(return_value=ActionResponse.success({'version': 'test'}))
    install_action(host, 'get_langbot_version', business)
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(altered))
    assert exc.value.error.code == 'permission_denied'
    business.assert_not_called()
    assert host.handler.current_action_context is None
    assert host.tenant.get() is None


@pytest.mark.asyncio
async def test_stale_generation_and_incomplete_binding_are_rejected(host):
    host.ap.workspace_service.get_execution_binding.return_value = host.binding.model_copy(
        update={'placement_generation': 8}
    )
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(host.binding))
    assert exc.value.error.code == 'permission_denied'
    incomplete = ActionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=7)
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(incomplete))
    assert exc.value.error.code == 'invalid_authentication'


@pytest.mark.asyncio
@pytest.mark.parametrize('session', [None, {'workspace': 'workspace-b'}, {'plugin': 'other/plugin'}])
async def test_run_context_cannot_cross_workspace_or_plugin(host, monkeypatch, session):
    actual = run_session(host)
    if session is None:
        actual = None
    elif 'workspace' in session:
        actual['authorization']['workspace_id'] = session['workspace']
    else:
        actual['plugin_identity'] = session['plugin']
    stub_run(monkeypatch, actual)
    business = AsyncMock(return_value=ActionResponse.success({'version': 'test'}))
    install_action(host, 'get_langbot_version', business)
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(host.binding, 'run-a'))
    assert exc.value.error.code == 'permission_denied'
    business.assert_not_called()


@pytest.mark.asyncio
async def test_run_identity_is_injected_without_removing_installation_privileges(host, monkeypatch):
    stub_run(monkeypatch, run_session(host))
    business = AsyncMock(return_value=ActionResponse.success({'version': 'test'}))
    install_action(host, 'get_langbot_version', business)
    await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(host.binding, 'run-a'))
    assert business.call_args.args[0] == {'run_id': 'run-a', 'caller_plugin_identity': 'author-a/plugin-a'}
    bots = AsyncMock(return_value=ActionResponse.success({'bots': []}))
    install_action(host, 'get_bots', bots)
    assert await host.api.invoke('execution.get_bots', ExecutionAPIContext(host.binding, 'run-a')) == {'bots': []}
    assert bots.call_args.args[0]['run_id'] == 'run-a'
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.get_prompt', ExecutionAPIContext(host.binding))
    assert exc.value.error.code == 'permission_denied'


@pytest.mark.asyncio
async def test_resource_denial_uses_real_secured_host_action(host, monkeypatch):
    stub_run(monkeypatch, run_session(host))
    host.ap.model_mgr = SimpleNamespace(get_model_by_uuid=AsyncMock())
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.invoke_llm',
            ExecutionAPIContext(host.binding, 'run-a'),
            {
                'llm_model_uuid': 'ungranted-model',
                'messages': [],
            },
        )
    assert 'not authorized' in exc.value.error.message
    host.ap.model_mgr.get_model_by_uuid.assert_not_called()
    assert host.handler.current_action_context is None


@pytest.mark.asyncio
async def test_run_capability_denial_uses_real_secured_host_action(host, monkeypatch):
    stub_run(monkeypatch, run_session(host))
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.state_get', ExecutionAPIContext(host.binding, 'run-a'), {'scope': 'conversation', 'key': 'x'}
        )
    assert 'not authorized' in exc.value.error.message
    assert host.handler.current_action_context is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'payload',
    [
        {'llm_model_uuid': 1, 'messages': []},
        {'llm_model_uuid': 'model', 'messages': 'invalid'},
        {'llm_model_uuid': 'model', 'messages': [], 'extra_args': {'x': object()}},
    ],
)
async def test_input_type_validation_precedes_provider_calls(host, payload):
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.invoke_llm', ExecutionAPIContext(host.binding), payload)
    assert exc.value.error.code == 'invalid_input'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'response',
    [
        ActionResponse.success({'tokens': 'wrong'}),
        ActionResponse.success({}),
        ActionResponse.success({'tokens': 1, 'unknown': object()}),
        {'tokens': 1},
    ],
)
async def test_invalid_output_is_not_reported_as_success(host, response):
    install_action(host, 'count_tokens', AsyncMock(return_value=response))
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.count_tokens', ExecutionAPIContext(host.binding), {'llm_model_uuid': 'model', 'messages': []}
        )
    assert exc.value.error.code == 'invalid_output'


@pytest.mark.asyncio
async def test_failure_and_cancellation_restore_outer_context(host):
    outer = host.binding.model_copy(update={'workspace_uuid': 'outer'})
    token = host.handler._current_action_context.set(outer)
    try:
        install_action(host, 'get_langbot_version', AsyncMock(side_effect=RuntimeError('private provider error')))
        with pytest.raises(ApplicationAPIException) as exc:
            await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(host.binding))
        assert exc.value.error.message == 'Execution operation failed'
        assert host.handler.current_action_context is outer
        install_action(host, 'get_langbot_version', AsyncMock(side_effect=asyncio.CancelledError()))
        with pytest.raises(asyncio.CancelledError):
            await host.api.invoke('execution.get_langbot_version', ExecutionAPIContext(host.binding))
        assert host.handler.current_action_context is outer
        assert host.tenant.get() is None
    finally:
        host.handler._current_action_context.reset(token)


@pytest.mark.asyncio
async def test_stream_isolates_context_from_consumer_and_closes_on_early_exit(host):
    closed = asyncio.Event()

    async def provider(data):
        try:
            assert host.handler.current_action_context == host.binding
            assert host.tenant.get() == 'workspace-a'
            yield ActionResponse.success({'chunk': {'text': 'first'}})
            await asyncio.Event().wait()
        finally:
            assert host.handler.current_action_context == host.binding
            closed.set()

    install_action(host, 'invoke_llm_stream', provider)
    stream = host.api.stream(
        'execution.invoke_llm_stream', ExecutionAPIContext(host.binding), {'llm_model_uuid': 'model', 'messages': []}
    )
    async with contextlib.aclosing(stream):
        assert await anext(stream) == {'chunk': {'text': 'first'}}
        assert host.handler.current_action_context is None
        assert host.tenant.get() is None
    assert closed.is_set()
    assert host.handler.current_action_context is None
    assert host.tenant.get() is None


@pytest.mark.asyncio
async def test_stream_reuses_output_validator_without_sharing_results(host, monkeypatch):
    from langbot.pkg.api.application import execution

    adapters = Mock(wraps=execution.TypeAdapter)
    monkeypatch.setattr(execution, 'TypeAdapter', adapters)
    chunk = ActionResponse.success({'chunk': {'parts': ['first']}})

    async def provider(data):
        yield chunk
        yield ActionResponse.success({'usage': {'total_tokens': 3}})
        yield chunk
        # A lax dict validator could silently coerce the bytes key to text.
        yield ActionResponse.success({'chunk': {b'text': 'bad'}})

    install_action(host, 'invoke_llm_stream', provider)
    for _ in range(2):
        stream = host.api.stream(
            'execution.invoke_llm_stream',
            ExecutionAPIContext(host.binding),
            {'llm_model_uuid': 'model', 'messages': []},
        )
        async with contextlib.aclosing(stream):
            first = await anext(stream)
            first['chunk']['parts'].append('consumer change')
            assert await anext(stream) == {'usage': {'total_tokens': 3}}
            assert await anext(stream) == {'chunk': {'parts': ['first']}}
            with pytest.raises(ApplicationAPIException) as exc:
                await anext(stream)
            assert exc.value.error.code == 'invalid_output'
    assert adapters.call_count <= 1


@pytest.mark.asyncio
async def test_stream_reports_late_failure_and_cancels_provider(host):
    closed = asyncio.Event()

    async def provider(data):
        try:
            yield ActionResponse.success({'chunk': {'text': 'first'}})
            yield ActionResponse.error('provider refused request')
        finally:
            closed.set()

    install_action(host, 'invoke_llm_stream', provider)
    async with contextlib.aclosing(
        host.api.stream(
            'execution.invoke_llm_stream',
            ExecutionAPIContext(host.binding),
            {'llm_model_uuid': 'model', 'messages': []},
        )
    ) as stream:
        assert await anext(stream) == {'chunk': {'text': 'first'}}
        with pytest.raises(ApplicationAPIException, match='provider refused request'):
            await anext(stream)
    assert closed.is_set()
    assert host.tenant.get() is None


@pytest.mark.asyncio
async def test_stream_cancellation_closes_provider(host):
    started, closed = asyncio.Event(), asyncio.Event()

    async def provider(data):
        try:
            started.set()
            await asyncio.Event().wait()
            yield ActionResponse.success({'chunk': {}})
        finally:
            closed.set()

    install_action(host, 'invoke_llm_stream', provider)
    stream = host.api.stream(
        'execution.invoke_llm_stream', ExecutionAPIContext(host.binding), {'llm_model_uuid': 'model', 'messages': []}
    )
    consumer = asyncio.create_task(anext(stream))
    await asyncio.wait_for(started.wait(), timeout=2)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert closed.is_set()
    assert host.handler.current_action_context is None
    assert host.tenant.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'operation,payload',
    [
        ('call_tool', {'tool_name': 'ungranted-tool', 'parameters': {}}),
        ('get_tool_detail', {'tool_name': 'ungranted-tool'}),
        ('retrieve_knowledge', {'kb_id': 'ungranted-kb', 'query_text': 'test'}),
        ('invoke_embedding', {'embedding_model_uuid': 'ungranted-model', 'texts': ['test']}),
        ('invoke_rerank', {'rerank_model_uuid': 'ungranted-model', 'query': 'test', 'documents': ['test']}),
        ('get_binary_storage', {'owner_type': 'workspace', 'key': 'key'}),
    ],
)
async def test_resource_families_preserve_frozen_grants(host, monkeypatch, operation, payload):
    stub_run(monkeypatch, run_session(host))
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(f'execution.{operation}', ExecutionAPIContext(host.binding, 'run-a'), payload)
    if operation in {'call_tool', 'get_tool_detail'}:
        assert exc.value.error.code == 'not_found'
    else:
        assert 'not authorized' in exc.value.error.message
    assert host.handler.current_action_context is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'operation,payload',
    [
        ('history_page', {}),
        ('event_get', {'event_id': 'event-a'}),
        ('bind_box', {'box_id': 'box-a'}),
        ('export_box_files', {'paths': ['report.txt']}),
        ('read_run_file', {'file_id': 'file-1'}),
        ('commit_run_files', {'file_ids': ['file-1']}),
    ],
)
async def test_run_capability_families_cannot_fall_back_to_plugin_access(host, monkeypatch, operation, payload):
    stub_run(monkeypatch, run_session(host))
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(f'execution.{operation}', ExecutionAPIContext(host.binding, 'run-a'), payload)
    assert 'not authorized' in exc.value.error.message


@pytest.mark.asyncio
async def test_box_export_preserves_structured_failure(host, monkeypatch):
    from langbot.pkg.box.export_errors import export_error

    stub_run(monkeypatch, run_session(host))
    error = export_error('file_bytes', limit=100, actual=101, path='report.txt')
    install_action(
        host,
        'export_box_files',
        AsyncMock(
            return_value=ActionResponse.error(
                str(error),
                data={'error': error.error.model_dump(mode='json')},
            )
        ),
    )
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.export_box_files', ExecutionAPIContext(host.binding, 'run-a'), {'paths': ['report.txt']}
        )
    assert exc.value.error.details['error']['code'] == 'box.export.limit_exceeded'
    assert exc.value.error.details['error']['details']['files_retained'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action,code,status,message',
    [
        ('export_box_files', 'invalid_output', 500, 'Invalid execution error details'),
        ('register_run_output', 'invalid_output', 500, 'Invalid execution error details'),
        ('steering_pull', 'application_error', 400, 'failed'),
    ],
)
async def test_file_actions_validate_structured_errors(host, monkeypatch, action, code, status, message):
    stub_run(monkeypatch, run_session(host))
    install_action(host, action, AsyncMock(return_value=ActionResponse.error('failed', data={'error': 'invalid'})))
    payload = {}
    if action == 'register_run_output':
        payload = {'filename': 'result.txt', 'content_base64': 'YQ==', 'upload_id': 'report'}
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(f'execution.{action}', ExecutionAPIContext(host.binding, 'run-a'), payload)
    error = exc.value.error
    assert (error.code, error.status_code, error.message, error.details) == (code, status, message, None)


@pytest.mark.asyncio
async def test_selected_tool_missing_from_workspace_catalog_cannot_execute(host, monkeypatch):
    session = run_session(host)
    session['authorization']['authorized_ids'] = {'tool': {'tool-a'}}
    session['authorization']['resources'] = {'tools': [{'tool_name': 'tool-a'}]}
    stub_run(monkeypatch, session)
    host.ap.tool_mgr.execute_func_call = AsyncMock()
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.call_tool', ExecutionAPIContext(host.binding, 'run-a'), {'tool_name': 'tool-a', 'parameters': {}}
        )
    assert exc.value.error.code == 'not_found'
    host.ap.tool_mgr.execute_func_call.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action,payload,error',
    [
        ('run_stats', {}, 'not authorized'),
        ('run_retry', {'target_run_id': 'other-run'}, 'run_id is required'),
        ('run_resume', {'target_run_id': 'other-run'}, 'run_id is required'),
        ('run_cancel_ack', {'target_run_id': 'other-run'}, 'run_id is required'),
    ],
)
async def test_runner_admin_operations_do_not_grant_admin_implicitly(host, action, payload, error):
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.' + action, ExecutionAPIContext(host.binding), payload)
    assert error in exc.value.error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action,payload,persistent',
    [('steering_ack', {'delivery_ids': ['delivery']}, True), ('run_get', {}, True), ('steering_pull', {}, False)],
)
async def test_expired_run_recovery_is_scoped_and_checks_workspace(host, monkeypatch, action, payload, persistent):
    stub_run(monkeypatch, None)
    session = run_session(host)
    session['authorization']['workspace_id'] = 'foreign-workspace'
    load = AsyncMock(return_value=session)
    monkeypatch.setattr('langbot.pkg.plugin.agent_run_support._load_persistent_agent_run_session', load)
    business = AsyncMock()
    install_action(host, action, business)
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(f'execution.{action}', ExecutionAPIContext(host.binding, 'run-a'), payload)
    assert exc.value.error.code == 'permission_denied'
    if persistent:
        load.assert_awaited_once_with('run-a', host.ap, action)
    else:
        load.assert_not_awaited()
    business.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action,payload',
    [
        ('steering_ack', {'delivery_ids': ['delivery']}),
        ('run_retry', {}),
        ('run_resume', {'from_sequence': 0}),
        ('run_cancel_ack', {'cleanup_confirmed': True}),
    ],
)
@pytest.mark.parametrize('denial', ['workspace', 'plugin', 'capability'])
async def test_recovery_operations_preserve_run_authorization(host, monkeypatch, action, payload, denial):
    session = run_session(host)
    if denial == 'workspace':
        session['authorization']['workspace_id'] = 'foreign-workspace'
    elif denial == 'plugin':
        session['plugin_identity'] = 'other/plugin'
    stub_run(monkeypatch, session)
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.' + action, ExecutionAPIContext(host.binding, run_id='run-a'), payload)
    if denial == 'capability':
        assert exc.value.error.code == 'application_error'
        assert 'not authorized' in exc.value.error.message
    else:
        assert exc.value.error.code == 'permission_denied'
        assert 'does not belong' in exc.value.error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action,payload',
    [
        ('steering_pull', {'claim': 'true'}),
        ('steering_ack', {'delivery_ids': ['']}),
        ('run_resume', {'from_sequence': -1}),
        ('run_cancel_ack', {'cleanup_confirmed': 'true'}),
        ('run_cancel_ack', {'expected_retry_count': -1}),
        ('run_cancel_ack', {'expected_retry_count': True}),
        ('run_cancel_ack', {'expected_retry_count': '1'}),
    ],
)
async def test_recovery_operations_reject_invalid_inputs(host, action, payload):
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke('execution.' + action, ExecutionAPIContext(host.binding, run_id='run-a'), payload)
    assert exc.value.error.code == 'invalid_input'


@pytest.mark.asyncio
async def test_query_identity_cannot_be_replaced_in_run_context(host, monkeypatch):
    stub_run(monkeypatch, run_session(host))
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.invoke_llm',
            ExecutionAPIContext(host.binding, 'run-a'),
            {
                'llm_model_uuid': 'model',
                'messages': [],
                'query_id': 'other-query',
            },
        )
    assert exc.value.error.code == 'invalid_input'


@pytest.mark.asyncio
async def test_provider_cancellation_cannot_leave_stream_consumer_waiting(host):
    async def provider(data):
        raise asyncio.CancelledError()
        yield

    install_action(host, 'invoke_llm_stream', provider)
    stream = host.api.stream(
        'execution.invoke_llm_stream', ExecutionAPIContext(host.binding), {'llm_model_uuid': 'model', 'messages': []}
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(anext(stream), timeout=2)
    assert host.tenant.get() is None


@pytest.mark.asyncio
async def test_concurrent_streams_keep_independent_installation_contexts(host):
    other = host.binding.model_copy(
        update={'workspace_uuid': 'workspace-b', 'installation_uuid': '00000000-0000-4000-8000-000000000002'}
    )
    host.handler.register_installation_binding(other, plugin_author='author-a', plugin_name='plugin-a')
    host.ap.workspace_service.get_execution_binding.side_effect = (
        lambda workspace, **kwargs: host.binding if workspace == 'workspace-a' else other
    )

    async def provider(data):
        workspace = host.handler.current_action_context.workspace_uuid
        for _ in range(2):
            await asyncio.sleep(0)
            assert host.handler.current_action_context.workspace_uuid == workspace
            assert host.tenant.get() == workspace
            yield ActionResponse.success({'chunk': {'workspace': workspace}})

    install_action(host, 'invoke_llm_stream', provider)

    async def consume(binding):
        results = []
        async with contextlib.aclosing(
            host.api.stream(
                'execution.invoke_llm_stream', ExecutionAPIContext(binding), {'llm_model_uuid': 'model', 'messages': []}
            )
        ) as stream:
            async for chunk in stream:
                assert host.handler.current_action_context is None
                assert host.tenant.get() is None
                results.append(chunk['chunk']['workspace'])
        return results

    assert await asyncio.gather(consume(host.binding), consume(other)) == [['workspace-a'] * 2, ['workspace-b'] * 2]


@pytest.mark.asyncio
async def test_tool_parameters_reach_legacy_plugin_and_run_handlers(host, monkeypatch):
    business = AsyncMock(return_value=ActionResponse.success({'result': 'ok'}))
    install_action(host, 'call_tool', business)
    await host.api.invoke(
        'execution.call_tool', ExecutionAPIContext(host.binding), {'tool_name': 'tool', 'parameters': {'x': 1}}
    )
    assert business.call_args.args[0]['tool_parameters'] == {'x': 1}
    assert 'parameters' not in business.call_args.args[0]
    stub_run(monkeypatch, run_session(host))
    await host.api.invoke('execution.call_tool', ExecutionAPIContext(host.binding, 'run-a'), {'tool_name': 'tool'})
    assert business.call_args.args[0]['parameters'] == {}
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.call_tool',
            ExecutionAPIContext(host.binding, 'run-a'),
            {'tool_name': 'tool', 'tool_parameters': {}},
        )
    assert exc.value.error.code == 'invalid_input'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action,payload,message',
    [
        ('call_platform_api', {'action': 'send_message'}, 'bot_uuid is required outside a run'),
        (
            'call_tool',
            {'tool_name': 'tool', 'parameters': {}, 'tool_parameters': None},
            'Supply either parameters or tool_parameters',
        ),
        ('set_query_var', {'query_id': 1, 'key': '', 'value': 1}, 'Query variable key must be a non-empty string'),
        ('set_query_var', {'key': 'k', 'value': 1}, 'Input does not match ExecutionSetQueryVariableInput'),
    ],
)
async def test_host_input_errors_precede_workspace_lookup(host, action, payload, message):
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(f'execution.{action}', ExecutionAPIContext(host.binding), payload)
    assert (exc.value.error.code, exc.value.error.message) == ('invalid_input', message)
    host.ap.workspace_service.get_execution_binding.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_send_uses_installation_grants_and_denies_foreign_workspace(host, monkeypatch):
    monkeypatch.setattr(
        'langbot.pkg.api.application.plugin_permissions.load_installation', AsyncMock(return_value=host.setting)
    )
    adapter = SimpleNamespace(send_message=AsyncMock(return_value={'message_id': 'sent'}))
    host.ap.platform_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
    host.handler._resource_exists = AsyncMock(return_value=True)
    stub_run(monkeypatch, run_session(host))
    payload = {
        'bot_uuid': 'bot-owned',
        'target_type': 'person',
        'target_id': 'recipient',
        'message_chain': [{'type': 'Plain', 'text': 'hello'}],
    }
    result = await host.api.invoke('execution.send_message', ExecutionAPIContext(host.binding, 'run-a'), payload)
    assert result['result']['message_id'] == 'sent'
    assert adapter.send_message.await_count == 1
    host.ap.persistence_mgr.execute_async.return_value = Mock(first=Mock(return_value=None))
    with pytest.raises(ApplicationAPIException) as error:
        await host.api.invoke(
            'execution.send_message', ExecutionAPIContext(host.binding), {**payload, 'bot_uuid': 'foreign'}
        )
    assert error.value.error.code == 'permission_denied'
    assert adapter.send_message.await_count == 1


@pytest.mark.asyncio
async def test_granted_bot_tool_is_not_limited_by_model_selection(host, monkeypatch):
    from langbot.pkg.agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME
    from langbot.pkg.api.context import ExecutionContext
    from langbot.pkg.provider.tools.loaders.platform import PlatformToolLoader
    from langbot.pkg.provider.tools.toolmgr import ToolManager

    definition = next(
        tool for tool in PLATFORM_TOOLS_BY_NAME.values() if tool.scope == 'platform' and tool.api == 'send_message'
    )
    session = run_session(host)
    session['authorization']['bot_id'] = 'bot-owned'
    session['authorization']['resources'] = {
        'tools': [
            {
                'tool_name': definition.name,
                'source': 'platform',
                'source_id': definition.name,
            }
        ]
    }
    session['execution_query'] = SimpleNamespace(
        instance_uuid=host.binding.instance_uuid,
        workspace_uuid=host.binding.workspace_uuid,
        placement_generation=host.binding.placement_generation,
        bot_uuid='bot-owned',
        pipeline_uuid=None,
        query_uuid='query-a',
        variables={},
        _execution_context=ExecutionContext(
            instance_uuid=host.binding.instance_uuid,
            workspace_uuid=host.binding.workspace_uuid,
            placement_generation=host.binding.placement_generation,
            bot_uuid='bot-owned',
            query_uuid='query-a',
        ),
    )
    stub_run(monkeypatch, session)
    adapter = SimpleNamespace(
        get_supported_apis=lambda: ['send_message'], send_message=AsyncMock(return_value={'message_id': 'sent'})
    )
    host.ap.platform_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
    tool_catalog = host.ap.tool_mgr.get_resolved_tool_catalog
    tool_mgr = ToolManager(host.ap)
    tool_mgr.platform_tool_loader = PlatformToolLoader(host.ap)
    tool_mgr.get_resolved_tool_catalog = tool_catalog
    host.ap.tool_mgr = tool_mgr
    result = await host.api.invoke(
        'execution.get_tool_detail', ExecutionAPIContext(host.binding, 'run-a'), {'tool_name': definition.name}
    )
    assert result['tool']['name'] == definition.name
    result = await host.api.invoke(
        'execution.call_tool',
        ExecutionAPIContext(host.binding, 'run-a'),
        {
            'tool_name': definition.name,
            'parameters': {'target_type': 'person', 'target_id': 'recipient', 'text': 'hello'},
        },
    )
    assert result['result']['message_id'] == 'sent'


@pytest.mark.asyncio
@pytest.mark.parametrize('run_id', [None, 'run-a'], ids=['plugin', 'runner'])
async def test_call_tool_serializes_mcp_content_elements(host, monkeypatch, run_id):
    """MCP tools return ContentElement models; call_tool must emit JSON, not fail output validation (#2999)."""
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    host.ap.tool_mgr.get_resolved_tool_catalog = AsyncMock(
        return_value=[{'name': 'tool-a', 'source': 'mcp', 'source_id': 'server-a'}]
    )
    host.ap.tool_mgr.execute_func_call = AsyncMock(
        return_value=[ContentElement.from_text('hello'), ContentElement.from_image_base64('data:image/png;base64,AAAA')]
    )
    host.ap.query_pool = SimpleNamespace(cached_queries={})
    payload = {'tool_name': 'tool-a', 'parameters': {}}
    if run_id:
        session = run_session(host)
        session['authorization']['authorized_ids'] = {'tool': {'tool-a'}}
        session['authorization']['resources'] = {
            'tools': [{'tool_name': 'tool-a', 'source': 'mcp', 'source_id': 'server-a'}]
        }
        stub_run(monkeypatch, session)
    else:
        monkeypatch.setattr(
            'langbot.pkg.api.application.plugin_permissions.load_installation', AsyncMock(return_value=host.setting)
        )
        host.handler._resource_exists = AsyncMock(return_value=True)

    result = await host.api.invoke('execution.call_tool', ExecutionAPIContext(host.binding, run_id), payload)

    value = result['result'] if run_id else result['tool_response']
    assert value[0]['type'] == 'text'
    assert value[0]['text'] == 'hello'
    assert value[1]['type'] == 'image_base64'
    host.ap.tool_mgr.execute_func_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_register_run_output_execution_requires_frozen_capability(host, monkeypatch):
    from langbot.pkg.plugin import output_file_actions

    query = SimpleNamespace()
    authorization = {'workspace_id': host.binding.workspace_uuid, 'available_apis': {'run_outputs': False}}
    session = {'authorization': authorization, 'execution_query': query, 'plugin_identity': 'author-a/plugin-a'}
    stub_run(monkeypatch, session)
    payload = {'filename': 'result.txt', 'mime_type': 'text/plain', 'content_base64': 'YWJj', 'upload_id': 'report'}
    write = AsyncMock(return_value={'file': {'id': 'local-handle'}})
    monkeypatch.setattr(output_file_actions, 'register_run_output', write)
    run = ExecutionAPIContext(host.binding, run_id='owned-run')
    for context in (ExecutionAPIContext(host.binding), run):
        with pytest.raises(ApplicationAPIException):
            await host.api.invoke('execution.register_run_output', context, payload)
    write.assert_not_awaited()
    authorization['available_apis']['run_outputs'] = True
    result = await host.api.invoke('execution.register_run_output', run, payload)
    assert result['file']['id'] == 'local-handle'
    write.assert_awaited_once_with(host.ap, query, 'owned-run', 'result.txt', 'YWJj', 'text/plain', 'report')


@pytest.mark.asyncio
async def test_run_output_action_preserves_structured_limit_error(host, monkeypatch):
    from langbot.pkg.box.export_errors import export_error
    from langbot.pkg.plugin import output_file_actions

    session = run_session(host, execution_query=SimpleNamespace())
    session['authorization']['available_apis'] = {'run_outputs': True}
    stub_run(monkeypatch, session)
    monkeypatch.setattr(
        host.handler, '_require_plugin_action_context', AsyncMock(return_value=(host.binding, host.setting))
    )
    failure = export_error('run_bytes', limit=100, actual=101, path='result.txt')
    monkeypatch.setattr(output_file_actions, 'register_run_output', AsyncMock(side_effect=failure))
    response = await host.handler._raw_actions['register_run_output'](
        {'run_id': 'run-a', 'caller_plugin_identity': 'author-a/plugin-a', 'filename': 'result.txt'}
    )
    assert response.code != 0 and response.message == str(failure)
    assert response.data == {'error': failure.error.model_dump(mode='json')}
    assert response.message.startswith('LANGBOT_EXPORT_V1:')
    with pytest.raises(ApplicationAPIException) as exc:
        await host.api.invoke(
            'execution.register_run_output',
            ExecutionAPIContext(host.binding, 'run-a'),
            {'filename': 'result.txt', 'content_base64': 'YQ==', 'upload_id': 'report'},
        )
    assert exc.value.error.message == response.message
    assert exc.value.error.details == response.data


@pytest.mark.asyncio
async def test_input_selection_crosses_the_execution_facade_without_inventing_fields(host, monkeypatch):
    stub_run(monkeypatch, run_session(host))
    context = ExecutionAPIContext(host.binding, 'run-a')
    refs = ['att-2', 'att-1']
    items = [{'ref': ref, 'size': 1, 'content': 'eA=='} for ref in refs]
    read = AsyncMock(return_value=ActionResponse.success({'items': items}))
    install_action(host, 'read_input_attachment', read)
    op = 'execution.read_input_attachment'
    for bad in (
        {},
        {'refs': []},
        {'refs': [' ']},
        {'refs': refs * 2},
        {'refs': refs, 'ref': 'a'},
        {'refs': refs, 'offset': None},
        {'refs': refs, 'length': 4},
        {'refs': list(map(str, range(21)))},
    ):
        with pytest.raises(ApplicationAPIException) as exc:
            await host.api.invoke(op, context, bad)
        assert exc.value.error.code == 'invalid_input'
    read.assert_not_awaited()
    response = await host.api.invoke(op, context, {'refs': refs})
    assert [item['ref'] for item in response['items']] == refs
    assert read.call_args.args[0] == {'refs': refs, 'run_id': 'run-a', 'caller_plugin_identity': 'author-a/plugin-a'}
    read.return_value = ActionResponse.success(items[0])
    assert (await host.api.invoke(op, context, {'ref': refs[0]}))['content'] == 'eA=='
    assert 'refs' not in read.call_args.args[0]


def test_batch_protocol_limits_fit_one_authorized_storage_read():
    from langbot_plugin.api.entities.builtin.runner.input import MAX_INPUT_BATCH_BYTES, MAX_INPUT_BATCH_FILES
    from langbot.pkg.storage.artifacts import MAX_ARTIFACT_BYTES, MAX_INPUT_FILES

    # A Runner delivery counts positions. Repeated assets can have distinct refs.
    assert 0 < MAX_INPUT_BATCH_FILES <= MAX_INPUT_FILES
    assert 0 < MAX_INPUT_BATCH_BYTES <= MAX_ARTIFACT_BYTES
