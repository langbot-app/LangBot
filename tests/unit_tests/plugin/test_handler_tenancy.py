from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
from langbot_plugin.entities.io.context import ActionContext, InstallationBinding, PluginWorkerPolicy, RuntimeIdentity
from langbot_plugin.entities.io.resp import ActionResponse
from langbot_plugin.runtime.io.connection import Connection
from langbot_plugin.runtime.io.connections.stdio import StdioConnection
from langbot_plugin.runtime.io.connections.ws import WebSocketConnection

from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode

from tests.utils.plugin_installations import install_legacy_plugin

pytestmark = pytest.mark.usefixtures('installed_legacy_plugin')


class EmptyResult:
    def first(self):
        return None

    def all(self):
        return []


class RecordingConnection(Connection):
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def receive(self) -> str:
        raise NotImplementedError

    async def close(self) -> None:
        return None


def workspace_context(workspace_uuid: str = 'workspace-a') -> ActionContext:
    return ActionContext(
        instance_uuid='instance-a',
        workspace_uuid=workspace_uuid,
        placement_generation=7,
    )


def make_handler(workspace_uuid: str = 'workspace-a', *, connection: Connection | None = None):
    context = workspace_context(workspace_uuid)
    app = SimpleNamespace(
        deployment=SimpleNamespace(mode='cloud'),
        persistence_mgr=SimpleNamespace(execute_async=AsyncMock(return_value=EmptyResult())),
        logger=Mock(),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(
                return_value=SimpleNamespace(
                    instance_uuid=context.instance_uuid,
                    workspace_uuid=context.workspace_uuid,
                    placement_generation=context.placement_generation,
                )
            )
        ),
    )
    runtime_handler = RuntimeConnectionHandler(
        connection if connection is not None else Mock(),
        AsyncMock(return_value=True),
        app,
    )
    installation_context = InstallationBinding(
        **context.model_dump(exclude_none=True),
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest='a' * 64,
    )
    runtime_handler.register_installation_binding(
        installation_context,
        plugin_author='author-a',
        plugin_name='plugin-a',
    )
    install_legacy_plugin(app, installation_context, 'author-a', 'plugin-a')
    return runtime_handler, app, installation_context


async def invoke_with_context(
    runtime_handler: RuntimeConnectionHandler,
    action_context: ActionContext,
    action: PluginToRuntimeAction,
    data: dict,
):
    token = runtime_handler._current_action_context.set(action_context)
    try:
        return await runtime_handler.actions[action.value](data)
    finally:
        runtime_handler._current_action_context.reset(token)


@pytest.mark.asyncio
async def test_plugin_action_requires_installation_capability():
    runtime_handler, _app, _installation_context = make_handler()

    with pytest.raises(ValueError, match='trusted Workspace context'):
        await runtime_handler.actions[PluginToRuntimeAction.GET_LANGBOT_VERSION.value]({})


@pytest.mark.asyncio
async def test_runtime_action_enters_trusted_workspace_scope():
    runtime_handler, app, installation_context = make_handler()
    scope_events: list[tuple[str, str]] = []

    @contextlib.asynccontextmanager
    async def tenant_scope(workspace_uuid: str):
        scope_events.append(('enter', workspace_uuid))
        try:
            yield SimpleNamespace()
        finally:
            scope_events.append(('exit', workspace_uuid))

    class RecordingPersistenceManager:
        def __init__(self, execute_async):
            self.execute_async = execute_async

        def tenant_scope(self, workspace_uuid: str):
            return tenant_scope(workspace_uuid)

    app.persistence_mgr = RecordingPersistenceManager(app.persistence_mgr.execute_async)

    response = await invoke_with_context(
        runtime_handler,
        installation_context,
        PluginToRuntimeAction.GET_LANGBOT_VERSION,
        {},
    )

    assert response.code == 0
    assert scope_events == [('enter', 'workspace-a'), ('exit', 'workspace-a')]


@pytest.mark.asyncio
async def test_blocked_llm_provider_does_not_hold_tenant_database_session():
    entered = asyncio.Event()
    release = asyncio.Event()
    observations: list[bool] = []
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    runtime_handler, app, installation_context = make_handler()
    app.persistence_mgr = manager

    async def invoke_llm(**_kwargs):
        observations.append(manager.current_session() is None)
        entered.set()
        await release.wait()
        observations.append(manager.current_session() is None)
        return SimpleNamespace(model_dump=lambda: {'role': 'assistant', 'content': 'ok'})

    app.model_mgr = SimpleNamespace(
        get_model_by_uuid=AsyncMock(
            return_value=SimpleNamespace(
                model_entity=SimpleNamespace(
                    workspace_uuid='workspace-a',
                    abilities=[],
                    extra_args={},
                ),
                provider=SimpleNamespace(invoke_llm=invoke_llm),
            )
        )
    )
    runtime_handler._require_plugin_action_context = AsyncMock(
        return_value=(
            installation_context,
            SimpleNamespace(plugin_author='author-a', plugin_name='plugin-a'),
        )
    )
    runtime_handler._require_active_action_context = AsyncMock()
    runtime_handler._resource_exists = AsyncMock(return_value=True)

    action = asyncio.create_task(
        invoke_with_context(
            runtime_handler,
            installation_context,
            PluginToRuntimeAction.INVOKE_LLM,
            {
                'llm_model_uuid': 'model-a',
                'messages': [],
            },
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert observations == [True]
        release.set()
        response = await action
        assert response.code == 0
        assert observations == [True, True]
    finally:
        release.set()
        await asyncio.wait_for(action, timeout=2)
        await engine.dispose()


@pytest.mark.asyncio
async def test_plugin_action_rejects_forged_installation_capability():
    runtime_handler, _app, installation_context = make_handler()
    forged = installation_context.model_copy(update={'installation_uuid': 'forged-installation'})

    with pytest.raises(
        ValueError,
        match='installation is not registered in this Workspace',
    ):
        await invoke_with_context(
            runtime_handler,
            forged,
            PluginToRuntimeAction.GET_LANGBOT_VERSION,
            {},
        )


@pytest.mark.asyncio
async def test_plugin_action_rejects_stale_workspace_generation():
    runtime_handler, app, installation_context = make_handler()
    app.workspace_service.get_execution_binding.side_effect = ValueError('generation is fenced')

    with pytest.raises(ValueError, match='generation is fenced'):
        await invoke_with_context(
            runtime_handler,
            installation_context,
            PluginToRuntimeAction.GET_LANGBOT_VERSION,
            {},
        )

    app.workspace_service.get_execution_binding.assert_awaited_once_with(
        'workspace-a',
        expected_generation=7,
    )


@pytest.mark.asyncio
async def test_query_uuid_and_forged_payload_workspace_cannot_cross_tenants():
    runtime_handler, app, installation_context = make_handler()
    query_a = SimpleNamespace(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=7,
        bot_uuid='bot-a',
    )
    query_b = SimpleNamespace(
        instance_uuid='instance-a',
        workspace_uuid='workspace-b',
        placement_generation=7,
        bot_uuid='bot-b',
    )

    async def get_query(workspace_uuid, query_uuid):
        return {
            ('workspace-a', 'query-a'): query_a,
            ('workspace-b', 'query-b'): query_b,
        }.get((workspace_uuid, query_uuid))

    app.query_pool = SimpleNamespace(
        get_query=AsyncMock(side_effect=get_query),
        get_query_by_legacy_id=AsyncMock(),
    )

    response = await invoke_with_context(
        runtime_handler,
        installation_context,
        PluginToRuntimeAction.GET_BOT_UUID,
        {
            'query_id': 2,
            'query_uuid': 'query-b',
            'workspace_uuid': 'workspace-b',
        },
    )

    assert response.code != 0
    app.query_pool.get_query.assert_awaited_once_with('workspace-a', 'query-b')


@pytest.mark.asyncio
async def test_legacy_query_id_fallback_is_workspace_scoped():
    runtime_handler, app, installation_context = make_handler()
    query = SimpleNamespace(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=7,
        bot_uuid='bot-a',
    )
    app.query_pool = SimpleNamespace(
        get_query=AsyncMock(),
        get_query_by_legacy_id=AsyncMock(return_value=query),
    )

    response = await invoke_with_context(
        runtime_handler,
        installation_context,
        PluginToRuntimeAction.GET_BOT_UUID,
        {'query_id': 19},
    )

    assert response.code == 0
    assert response.data == {'bot_uuid': 'bot-a'}
    app.query_pool.get_query_by_legacy_id.assert_awaited_once_with(
        'workspace-a',
        19,
    )


def test_runtime_connection_is_instance_scoped_and_unbound():
    runtime_handler, _app, _installation_context = make_handler()
    assert runtime_handler.bound_action_context is None


@pytest.mark.parametrize('connection', [RecordingConnection(), StdioConnection(Mock(), Mock())])
def test_non_websocket_runtime_connections_keep_worker_decoding(connection):
    runtime_handler, _, _ = make_handler(connection=connection)
    assert runtime_handler.inline_small_messages is False


@pytest.mark.asyncio
async def test_websocket_inline_messages_still_require_current_installation():
    incoming = asyncio.Queue()
    replies = asyncio.Queue()

    async def receive(*, decode):
        yield await incoming.get()

    async def send(message, **kwargs):
        replies.put_nowait(json.loads(message))

    connection = WebSocketConnection(SimpleNamespace(recv_streaming=receive, send=send))
    runtime_handler, _, binding = make_handler(connection=connection)
    assert runtime_handler.inline_small_messages is True

    async def request(seq_id, context):
        action = PluginToRuntimeAction.GET_LANGBOT_VERSION.value
        frame = {'seq_id': seq_id, 'action': action, 'data': {}, 'context': context}
        incoming.put_nowait(json.dumps(frame))
        reply = await asyncio.wait_for(replies.get(), timeout=2)
        assert reply['seq_id'] == seq_id
        return reply

    task = asyncio.create_task(runtime_handler.run())
    try:
        missing = await request(1, None)
        assert missing['code'] != 0 and 'complete InstallationBinding' in missing['message']
        stale = await request(2, {**binding.model_dump(), 'runtime_revision': 2})
        assert stale['code'] != 0 and 'revision or artifact is stale' in stale['message']
        assert (await request(3, binding.model_dump()))['code'] == 0
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def test_explicit_installation_scope_overrides_nested_inbound_context():
    runtime_handler, _app, target_binding = make_handler()
    caller_context = workspace_context().for_installation('legacy-caller')
    token = runtime_handler._current_action_context.set(caller_context)
    try:
        assert runtime_handler.resolve_outbound_action_context(None) == caller_context
        with runtime_handler.installation_scope(target_binding):
            assert runtime_handler.resolve_outbound_action_context(None) == target_binding
        with runtime_handler.installation_scope(None):
            assert runtime_handler.resolve_outbound_action_context(None) is None
        assert runtime_handler.resolve_outbound_action_context(None) == caller_context
    finally:
        runtime_handler._current_action_context.reset(token)


def test_inbound_tenant_action_requires_complete_installation_envelope():
    runtime_handler, _app, installation_context = make_handler()

    assert (
        runtime_handler.validate_inbound_action_context(
            PluginToRuntimeAction.GET_BOTS.value,
            installation_context,
        )
        == installation_context
    )
    with pytest.raises(ValueError, match='complete InstallationBinding'):
        runtime_handler.validate_inbound_action_context(
            PluginToRuntimeAction.GET_BOTS.value,
            workspace_context('workspace-b').for_installation('installation-b'),
        )


@pytest.mark.asyncio
async def test_legacy_oss_worker_capability_remains_usable_after_identity_migration():
    runtime_handler, app, installation_context = make_handler()
    app.deployment = SimpleNamespace(mode='oss')
    setting = SimpleNamespace(
        plugin_author='author-a',
        plugin_name='plugin-a',
        installation_uuid=installation_context.installation_uuid,
        runtime_revision=installation_context.runtime_revision,
        artifact_digest=installation_context.artifact_digest,
    )
    result = Mock()
    result.first.return_value = setting
    app.persistence_mgr.execute_async.return_value = result
    legacy_context = workspace_context().for_installation(installation_context.installation_uuid)

    assert (
        runtime_handler.validate_inbound_action_context(
            PluginToRuntimeAction.GET_LANGBOT_VERSION.value,
            legacy_context,
        )
        == legacy_context
    )
    response = await invoke_with_context(
        runtime_handler,
        legacy_context,
        PluginToRuntimeAction.GET_LANGBOT_VERSION,
        {},
    )

    assert response.code == 0


@pytest.mark.asyncio
async def test_legacy_oss_knowledge_file_reply_uses_complete_installation_binding():
    runtime_handler, app, installation_context = make_handler()
    app.deployment = SimpleNamespace(mode='oss')
    setting = SimpleNamespace(
        plugin_author='author-a',
        plugin_name='plugin-a',
        installation_uuid=installation_context.installation_uuid,
        runtime_revision=installation_context.runtime_revision,
        artifact_digest=installation_context.artifact_digest,
    )
    result = Mock()
    result.first.return_value = setting
    app.persistence_mgr.execute_async.return_value = result
    app.rag_runtime_service = SimpleNamespace(
        get_file_stream=AsyncMock(return_value=b'knowledge-file'),
    )
    runtime_handler.send_file = AsyncMock(return_value='knowledge-file-key')
    legacy_context = workspace_context().for_installation(installation_context.installation_uuid)

    response = await invoke_with_context(
        runtime_handler,
        legacy_context,
        PluginToRuntimeAction.GET_KNOWLEDEGE_FILE_STREAM,
        {'storage_path': 'knowledge/file.txt'},
    )

    assert response.code == 0
    assert response.data == {'file_key': 'knowledge-file-key'}
    runtime_handler.send_file.assert_awaited_once_with(
        b'knowledge-file',
        '',
        action_context=installation_context,
    )


def test_installation_uuid_cannot_move_between_workspaces():
    runtime_handler, _app, binding = make_handler()
    moved = binding.model_copy(update={'workspace_uuid': 'workspace-b', 'runtime_revision': 2})

    with pytest.raises(ValueError, match='cannot move between Workspaces'):
        runtime_handler.register_installation_binding(
            moved,
            plugin_author='author-a',
            plugin_name='plugin-a',
        )


@pytest.mark.asyncio
async def test_newer_revision_fences_old_binding():
    runtime_handler, _app, binding = make_handler()
    newer = binding.model_copy(update={'runtime_revision': 2, 'artifact_digest': 'b' * 64})
    runtime_handler.register_installation_binding(
        newer,
        plugin_author='author-a',
        plugin_name='plugin-a',
    )
    with pytest.raises(ValueError, match='revision or artifact is stale'):
        await runtime_handler._resolve_installation_identity(binding)


@pytest.mark.asyncio
async def test_plugin_vector_action_forwards_trusted_context_and_logical_collection():
    runtime_handler, app, installation_context = make_handler()
    app.rag_runtime_service = SimpleNamespace(vector_upsert=AsyncMock(), vector_delete=AsyncMock(return_value=1))

    response = await invoke_with_context(
        runtime_handler,
        installation_context,
        PluginToRuntimeAction.VECTOR_UPSERT,
        {
            'workspace_uuid': 'workspace-forged',
            'collection_id': 'plugin-supplied-name',
            'vectors': [[0.1]],
            'ids': ['point-a'],
        },
    )

    assert response.code == 0
    execution_context = app.rag_runtime_service.vector_upsert.await_args.args[0]
    assert execution_context == ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=7,
    )
    assert app.rag_runtime_service.vector_upsert.await_args.args[1] == 'plugin-supplied-name'
    assert app.rag_runtime_service.vector_upsert.await_args.kwargs['plugin_id'] == 'author-a/plugin-a'

    deleted = await invoke_with_context(
        runtime_handler,
        installation_context,
        PluginToRuntimeAction.VECTOR_DELETE,
        {'collection_id': 'plugin-supplied-name', 'file_ids': ['file-a']},
    )
    assert deleted.code == 0
    assert app.rag_runtime_service.vector_delete.await_args.kwargs['plugin_id'] == 'author-a/plugin-a'


@pytest.mark.asyncio
@pytest.mark.parametrize('capability', [None, True, False, 1])
async def test_host_to_runtime_action_carries_trusted_connector_context(capability):
    app = SimpleNamespace(logger=Mock())
    connection = RecordingConnection()
    runtime_handler = RuntimeConnectionHandler(
        connection,
        AsyncMock(return_value=True),
        app,
    )

    task = asyncio.create_task(
        runtime_handler.set_runtime_config(
            runtime_identity=RuntimeIdentity(instance_uuid='instance-a', runtime_id='runtime-a'),
            worker_policy=PluginWorkerPolicy(
                max_cpus=1.0,
                max_memory_mb=256,
                max_pids=32,
                max_open_files=64,
                max_file_size_mb=128,
            ),
            runtime_profile='oss_dev',
            cloud_service_url=None,
        )
    )
    for _ in range(10):
        if connection.sent:
            break
        await asyncio.sleep(0)
    request = json.loads(connection.sent[0])
    runtime_handler.resp_waiters[request['seq_id']].set_result(
        ActionResponse.success({} if capability is None else {'event_batch': capability})
    )
    await task
    assert runtime_handler.supports_event_batch is (capability is True)

    assert request['data']['runtime_identity'] == {
        'instance_uuid': 'instance-a',
        'runtime_id': 'runtime-a',
    }
    assert request.get('context') is None


@pytest.mark.asyncio
async def test_get_debug_info_converts_execution_context_to_sdk_action_context():
    runtime_handler, _app, _installation_context = make_handler()
    runtime_handler.call_action = AsyncMock(return_value={'plugin_debug_key': 'debug-key'})
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=7,
    )

    result = await runtime_handler.get_debug_info(execution_context)

    assert result == {'plugin_debug_key': 'debug-key'}
    assert runtime_handler.call_action.await_args.kwargs['action_context'] == ActionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=7,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['cancel', 'timeout'])
async def test_event_batch_cancels_remote_dispatch_and_cleans_waiters(failure):
    from langbot_plugin.entities.io.errors import ActionCallTimeoutError

    runtime_handler, _, binding = make_handler()
    connection = RecordingConnection()
    runtime_handler.conn = connection
    second = binding.model_copy(update={'installation_uuid': '00000000-0000-4000-8000-000000000002'})
    call_action = runtime_handler.call_action

    async def short_call(action, data, **kwargs):
        if action.value == 'emit_event' and failure == 'timeout':
            kwargs['timeout'] = 0.01
        return await call_action(action, data, **kwargs)

    runtime_handler.call_action = short_call
    with runtime_handler.installation_scope(binding):
        task = asyncio.create_task(runtime_handler.emit_event({}, installation_bindings=[binding, second]))
    while not connection.sent:
        await asyncio.sleep(0)
    original = json.loads(connection.sent[0])
    if failure == 'cancel':
        task.cancel()
    async with asyncio.timeout(2):
        while len(connection.sent) < 2:
            await asyncio.sleep(0)
    cancellation = json.loads(connection.sent[1])
    assert cancellation['action'] == '__cancel_action'
    assert cancellation['data'] == {'seq_id': original['seq_id']}
    assert cancellation['context'] == original['context'] == binding.model_dump()
    runtime_handler.resp_waiters[cancellation['seq_id']].set_result(ActionResponse.success({'accepted': True}))
    with pytest.raises(asyncio.CancelledError if failure == 'cancel' else ActionCallTimeoutError):
        await task
    assert runtime_handler.resp_waiters == {}
    assert runtime_handler.resp_queues == {}


@pytest.mark.asyncio
async def test_passage_reads_recheck_query_workspace_and_pipeline_knowledge_scope():
    host, app, binding = make_handler()
    query = SimpleNamespace(
        instance_uuid=binding.instance_uuid,
        workspace_uuid=binding.workspace_uuid,
        placement_generation=binding.placement_generation,
        variables={'_knowledge_base_uuids': ['kb', 'other'], '_host_configured_knowledge_base_uuids': ['kb']},
    )
    app.query_pool = SimpleNamespace(get_query=AsyncMock(return_value=query))
    kb = SimpleNamespace(read_passages=AsyncMock(return_value={'document_id': 'doc', 'items': [], 'next_offset': None}))
    app.rag_mgr = SimpleNamespace(get_knowledge_base_by_uuid=AsyncMock(return_value=kb))
    args = dict(query_id=7, query_uuid='opaque', kb_id='kb', chunk_id='chunk')

    async def read(**change):
        return await invoke_with_context(host, binding, PluginToRuntimeAction.READ_KNOWLEDGE_BASE, {**args, **change})

    ok = await read()
    assert ok.code == 0 and ok.data['document_id'] == 'doc'
    app.query_pool.get_query.assert_awaited_with(binding.workspace_uuid, 'opaque')
    denied = await read(kb_id='other')
    assert denied.code != 0 and 'items' not in denied.data
    assert (await read(query_id=None)).code != 0
    query.placement_generation += 1
    assert (await read()).code != 0
    query.placement_generation -= 1
    assert kb.read_passages.await_count == 1

    for extra in [
        {'document_id': 'doc'},
        {'window': 4},
        {'window': -1},
        {'window': True},
        {'limit': 2000},
        {'chunk_id': None},
        {'text_offset': 100},
    ]:
        assert (await read(**extra)).code != 0
    assert kb.read_passages.await_count == 1

    async def revoke_during_read(*args, **kwargs):
        query.variables['_knowledge_base_uuids'] = []
        return {'document_id': 'doc', 'items': [{'text': 'revoked'}], 'next_offset': None}

    kb.read_passages.side_effect = revoke_during_read
    revoked = await read()
    assert revoked.code != 0 and 'items' not in revoked.data
    assert kb.read_passages.await_count == 2

    query.variables['_knowledge_base_uuids'] = ['kb']

    async def remove_capability(*args, **kwargs):
        app.test_plugin_installation.permission_grants = {'capabilities': [], 'workspace_operations': []}
        return {'document_id': 'doc', 'items': [{'text': 'revoked'}], 'next_offset': None}

    kb.read_passages.side_effect = remove_capability
    assert (await read()).code != 0
    assert (await read()).code != 0
    assert kb.read_passages.await_count == 3


@contextlib.asynccontextmanager
async def passage_run():
    host, app, binding = make_handler()
    ctx = RunnerContext(
        run_id=str(uuid4()),
        trigger={'type': 'user_message'},
        event={'event_id': 'event', 'event_type': 'message.received', 'source': 'platform'},
        input={'text': 'Read the next passage'},
        delivery={'surface': 'test'},
        runtime={},
        resources={
            'knowledge_bases': [
                {'kb_id': 'kb', 'operations': ['retrieve']},
                {'kb_id': 'list-only', 'operations': ['list']},
            ]
        },
    )
    kb = SimpleNamespace(read_passages=AsyncMock())
    app.rag_mgr = SimpleNamespace(get_knowledge_base_by_uuid=AsyncMock(return_value=kb))
    registry = get_session_registry()

    async def register():
        await registry.register(
            run_id=ctx.run_id,
            runner_id='plugin:author-a/plugin-a/default',
            query_id=None,
            plugin_identity='author-a/plugin-a',
            workspace_id=binding.workspace_uuid,
            resources=ctx.resources.model_dump(),
        )

    await register()
    try:
        yield host, app, binding, ctx, kb, register
    finally:
        await registry.unregister(ctx.run_id)


@pytest.mark.asyncio
async def test_runner_passage_reads_route_through_sdk_and_enforce_frozen_grants():
    async with passage_run() as (host, app, binding, ctx, kb, _):
        action = PluginToRuntimeAction.READ_KNOWLEDGE_BASE
        page = {'document_id': 'doc', 'items': [{'chunk_id': 'hit', 'text': 'paragraph'}], 'next_offset': None}
        kb.read_passages.return_value = page

        async def dispatch(request_action, data, *args, **kwargs):
            assert request_action == action and data['run_id'] == ctx.run_id
            response = await invoke_with_context(host, binding, request_action, data)
            assert response.code == 0, response.message
            return response.data

        proxy = RunnerAPIProxy(ctx, SimpleNamespace(call_action=dispatch))
        assert await proxy.read_knowledge_base('kb', chunk_id='hit', window=0) == page
        assert kb.read_passages.await_args.kwargs == {'chunk_id': 'hit', 'window': 0}
        # The Host must independently reject invalid requests even if the SDK did not check them.
        args = {'run_id': ctx.run_id, 'kb_id': 'kb', 'document_id': 'doc'}
        for change in (
            {'kb_id': 'list-only'},
            {'kb_id': 'other'},
            {'query_id': 7},
            {'caller_plugin_identity': 'other/plugin'},
        ):
            denied = await invoke_with_context(host, binding, action, {**args, **change})
            assert denied.code != 0 and 'items' not in denied.data
        app.rag_mgr.get_knowledge_base_by_uuid.assert_awaited_once()
        kb.read_passages.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['revoked', 'expired', 'replaced'])
async def test_runner_passage_reads_discard_results_if_authority_changes(change):
    async with passage_run() as (host, app, binding, ctx, kb, register):

        async def change_during_read(*args, **kwargs):
            if change == 'revoked':
                app.test_plugin_installation.permission_grants = {'capabilities': [], 'workspace_operations': []}
            else:
                await get_session_registry().unregister(ctx.run_id)
                if change == 'replaced':
                    # Even a new run with identical grants cannot inherit the in-flight result.
                    await register()
            return {'document_id': 'doc', 'items': [{'text': 'withheld'}], 'next_offset': None}

        kb.read_passages.side_effect = change_during_read
        denied = await invoke_with_context(
            host,
            binding,
            PluginToRuntimeAction.READ_KNOWLEDGE_BASE,
            {'run_id': ctx.run_id, 'kb_id': 'kb', 'document_id': 'doc'},
        )
        kb.read_passages.assert_awaited_once()
        assert denied.code != 0 and 'items' not in denied.data
