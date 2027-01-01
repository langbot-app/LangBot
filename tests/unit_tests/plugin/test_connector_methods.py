"""Exercise the Core connector through workspace storage and the Runtime protocol."""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event
from langbot_plugin.api.entities.events import PersonMessageReceived
from langbot_plugin.entities.io.actions.enums import CommonAction, LangBotToRuntimeAction as Action
from langbot_plugin.entities.io.context import InstallationBinding, PluginExecutionMode

from tests.factories import text_query
from langbot import __version__
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.application.plugin_capabilities import LEGACY_CAPABILITIES
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.workspace import WorkspaceExecutionState
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.plugin.connector import PluginRuntimeConnector
from langbot.pkg.plugin.errors import PluginConfigConflict, PluginRuntimeNotConnectedError
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError, WorkspaceNotFoundError
from langbot.pkg.workspace.policy import CloudWorkspacePolicy
from langbot.pkg.workspace.service import WorkspaceService

pytestmark = pytest.mark.asyncio

TEST_EXECUTION_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)
TEST_INSTALLATION_BINDING = InstallationBinding(
    instance_uuid=TEST_EXECUTION_CONTEXT.instance_uuid,
    workspace_uuid=TEST_EXECUTION_CONTEXT.workspace_uuid,
    placement_generation=TEST_EXECUTION_CONTEXT.placement_generation,
    installation_uuid='00000000-0000-4000-8000-000000000001',
    runtime_revision=1,
    artifact_digest='a' * 64,
)


async def disconnected(*_):
    return False


def create_mock_connector():
    """Compatibility fixture for media, download and runner stream tests in adjacent files."""
    app = Mock()
    app.instance_config.data = {'plugin': {'enable': True}}
    connector = PluginRuntimeConnector(app, disconnected)
    connector._execution_context.set(TEST_EXECUTION_CONTEXT)
    connector._operation_bindings = AsyncMock(return_value=[TEST_INSTALLATION_BINDING])
    connector._target_binding = AsyncMock(return_value=TEST_INSTALLATION_BINDING)
    connector._prepare_workspace_context = AsyncMock(return_value=(TEST_EXECUTION_CONTEXT, []))
    return connector


def configure_handler(connector, runtime_handler):
    runtime_handler.installation_scope = lambda _binding: nullcontext()
    connector.handler = runtime_handler
    return runtime_handler


class LocalRuntime(RuntimeConnectionHandler):
    """Keep the SDK action encoders and installation scopes. Only replace network I/O."""

    def __init__(self, app):
        super().__init__(object(), disconnected, app)
        self.activations = []

    async def call_action(self, action, data, **kwargs):
        if action == CommonAction.PING:
            return {'status': 'ok'}
        binding = self.require_outbound_installation_context()
        if action == Action.APPLY_PLUGIN_INSTALLATION:
            self.activations.append((binding, data['enabled'], data['execution_mode']))
            return {'state': 'running'}
        return await self.respond(action, binding, data)

    async def respond(self, action, binding, data):
        raise AssertionError(f'Unexpected Runtime action: {action}')


def installation(name, workspace='workspace-a', **fields):
    manifest = {'metadata': {'author': 'author', 'name': name}}
    return PluginSetting(
        workspace_uuid=workspace,
        plugin_author='author',
        plugin_name=name,
        install_info={'_manifest': manifest, 'version': '1.0', '_internal': 'private'},
        permission_declaration={},
        permission_snapshot={} if fields.get('enabled', True) else None,
        **fields,
    )


@pytest.fixture
async def connector(plugin_db):
    connection = await plugin_db.connection()
    await connection.run_sync(WorkspaceExecutionState.__table__.create)
    for workspace in ('workspace-a', 'workspace-b'):
        plugin_db.add(WorkspaceExecutionState(workspace_uuid=workspace, instance_uuid='instance-a', source='cloud'))
    plugin_db.add(installation('engine', 'workspace-b'))
    plugin_db.add(
        installation(
            'engine',
            installation_uuid=TEST_INSTALLATION_BINDING.installation_uuid,
            artifact_digest=TEST_INSTALLATION_BINDING.artifact_digest,
            created_at=datetime(2026, 1, 1),
        )
    )
    await plugin_db.commit()

    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=logging.getLogger(__name__),
    )
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: plugin_db.bind)
    app.workspace_service = WorkspaceService(app, policy=CloudWorkspacePolicy(), instance_uuid='instance-a')
    core = PluginRuntimeConnector(app, disconnected)
    core.handler = LocalRuntime(app)
    await core.require_workspace_context(TEST_EXECUTION_CONTEXT)
    return core


async def test_runner_checks_both_payload_and_current_placement(connector, plugin_db):
    async def stream(action, data, **kwargs):
        assert action == Action.RUN_RUNNER
        yield {
            'type': 'run.completed',
            'workspace': connector.handler.require_outbound_installation_context().workspace_uuid,
        }

    async def run(workspace):
        context = {'conversation': {'workspace_id': workspace}}
        return [frame async for frame in connector.run_runner('author', 'engine', 'default', context)]

    connector.handler.call_action_generator = stream
    assert await run('workspace-a') == [{'type': 'run.completed', 'workspace': 'workspace-a'}]
    with pytest.raises(WorkspaceNotFoundError):
        await run('workspace-b')
    placement = await plugin_db.get(WorkspaceExecutionState, 'workspace-a')
    placement.active_generation += 1
    await plugin_db.commit()
    with pytest.raises(WorkspaceGenerationMismatchError):
        await run('workspace-a')


async def test_plugin_catalog_orders_and_filters_only_this_workspace(connector, plugin_db):
    newer = installation('newer', created_at=datetime(2026, 2, 1))
    debug = installation('debug', created_at=datetime(2025, 1, 1))
    engine = await plugin_db.get(PluginSetting, ('workspace-a', 'author', 'engine'))
    engine.permission_declaration = None
    engine.permission_snapshot = {'workspace_operations': [], 'capabilities': sorted(LEGACY_CAPABILITIES)}
    plugin_db.add_all([newer, debug])
    await plugin_db.commit()
    names = {
        newer.installation_uuid: 'newer',
        debug.installation_uuid: 'debug',
        TEST_INSTALLATION_BINDING.installation_uuid: 'engine',
    }

    async def catalog(action, binding, data):
        name = names[binding.installation_uuid]
        kind = 'Command' if name == 'engine' else 'Tool'
        plugin = {
            'manifest': {'manifest': {'metadata': {'author': 'author', 'name': name}}},
            'debug': name == 'debug',
            'components': [{'manifest': {'manifest': {'kind': kind}}}],
            'install_source': 'runtime',
        }
        if action == Action.LIST_PLUGINS:
            return {'plugins': [plugin]}
        assert action == Action.GET_PLUGIN_INFO
        assert (data['author'], data['plugin_name']) == ('author', name)
        return {'plugin': plugin}

    connector.handler.respond = catalog

    def plugin_names(entries):
        return [p['manifest']['manifest']['metadata']['name'] for p in entries]

    entries = await connector.list_plugins()
    assert plugin_names(entries) == ['debug', 'newer', 'engine']
    assert plugin_names(await connector.list_plugins(['Command'])) == ['engine']
    assert plugin_names(await connector.list_plugins(['Tool'])) == ['debug', 'newer']
    debug_info, _, info = entries
    assert debug_info['install_source'] == 'runtime'
    assert info['install_source'] == 'github'
    assert info['install_info'] == {'version': '1.0'}
    assert info['compatibility'] == {'status': 'unspecified', 'current': __version__, 'min': None, 'max': None}
    assert info['tombstone'] is None
    detail = await connector.get_plugin_info('author', 'engine')
    assert detail['compatibility'] == info['compatibility']
    assert detail['permission_status'] == {'compatibility_mode': True, 'pending_confirmation': False}
    assert detail['install_info'] == info['install_info']


async def test_pending_confirmation_and_absent_plugins_without_runtime(connector, plugin_db):
    pending = installation('pending', enabled=False)
    plugin_db.add(pending)
    await plugin_db.commit()
    del connector.handler
    assert await connector.get_plugin_info('author', 'missing') is None
    info = await connector.get_plugin_info('author', 'pending')
    assert info['status'] == 'pending_confirmation'
    assert info['permission_status'] == {'compatibility_mode': False, 'pending_confirmation': True}
    (listed,) = await connector.list_plugins()
    assert listed['status'] == info['status']
    assert listed['permission_status'] == info['permission_status']


@pytest.mark.parametrize('change', ['restart', 'uninstall', 'no_manifest', 'timeout'])
async def test_details_follow_live_installation_during_worker_lookup(connector, plugin_db, change):
    row = await plugin_db.get(PluginSetting, ('workspace-a', 'author', 'engine'))

    async def lookup(action, binding, data):
        assert action == Action.GET_PLUGIN_INFO and binding == TEST_INSTALLATION_BINDING
        if change == 'timeout':
            raise TimeoutError('no response')
        if change == 'uninstall':
            await plugin_db.delete(row)
        elif change == 'no_manifest':
            row.install_info = {}
        else:
            row.config = {'depot': 'new'}
        await plugin_db.commit()
        return {'plugin': None}

    connector.handler.respond = lookup
    if change == 'timeout':
        with pytest.raises(TimeoutError, match='no response'):
            await connector.get_plugin_info('author', 'engine')
        return

    info = await connector.get_plugin_info('author', 'engine')
    if change != 'restart':
        assert info is None
        return
    assert info['status'] == 'unmounted'
    assert info['enabled'] is True
    assert info['plugin_config'] == {'depot': 'new'}
    assert info['components'] == []
    assert info['manifest']['manifest'] == row.install_info['_manifest']
    assert info['install_info'] == {'version': '1.0'}
    assert not info['permission_status']['pending_confirmation']


async def test_discovery_while_runtime_is_disconnected(connector):
    assert await connector.ping_plugin_runtime() == {'status': 'ok'}
    # The managed transport exists, but has not completed its handshake.
    connector._transport_task = asyncio.current_task()
    assert await connector.list_plugins() == []
    assert await connector.list_knowledge_engines() == []
    del connector.handler
    assert await connector.list_plugins() == []
    assert await connector.list_knowledge_engines() == []
    with pytest.raises(PluginRuntimeNotConnectedError):
        await connector.ping_plugin_runtime()


async def test_disabled_plugins_offer_no_components_or_retrieval(connector):
    connector.is_enable_plugin = False
    assert await connector.list_plugins() == []
    assert await connector.list_knowledge_engines() == []
    assert await connector.list_commands() == []
    assert await connector.list_tools() == []
    assert await connector.get_debug_info(TEST_EXECUTION_CONTEXT) == {}
    assert await connector.retrieve_knowledge('author', 'engine', 'retriever', {}) == {'results': []}


async def test_knowledge_engine_round_trip_is_scoped_to_the_requested_workspace(connector):
    stores = {}
    engine = 'author/engine'
    descriptor = {'plugin_id': engine, 'name': 'Engine'}

    async def knowledge(action, binding, data):
        installation_id = binding.installation_uuid
        if action == Action.LIST_KNOWLEDGE_ENGINES:
            return {'engines': [descriptor]}
        assert (data['plugin_author'], data['plugin_name']) == ('author', 'engine')
        if action == Action.GET_RAG_CREATION_SETTINGS_SCHEMA:
            return {'properties': {'model': {'type': 'string'}}}
        if action == Action.GET_RAG_RETRIEVAL_SETTINGS_SCHEMA:
            return {'properties': {'top_k': {'type': 'integer'}}}
        if action == Action.RAG_ON_KB_CREATE:
            stores[installation_id, data['kb_id']] = {}
            return {'model': data['config']['model']}
        if action == Action.RAG_INGEST_DOCUMENT:
            doc = data['context']
            stores[installation_id, doc['kb_id']][doc['document_id']] = doc['text']
            return {'status': 'success'}
        if action == Action.RETRIEVE_KNOWLEDGE:
            query = data['retrieval_context']
            assert data['retriever_name'] == ''
            docs = stores[installation_id, query['kb_id']]
            hits = [
                {'id': key, 'content': [{'type': 'text', 'text': text}], 'distance': 0.1, 'metadata': {}}
                for key, text in docs.items()
                if query['query'] in text
            ]
            return {'results': hits}
        if action == Action.RAG_DELETE_DOCUMENT:
            docs = stores.get((installation_id, data['kb_id']), {})
            return {'success': docs.pop(data['document_id'], None) is not None}
        assert action == Action.RAG_ON_KB_DELETE
        del stores[installation_id, data['kb_id']]
        return {'status': 'ok'}

    connector.handler.respond = knowledge
    assert await connector.list_knowledge_engines() == [descriptor]
    assert await connector.get_rag_creation_schema(engine) == {'properties': {'model': {'type': 'string'}}}
    assert await connector.get_rag_retrieval_schema(engine) == {'properties': {'top_k': {'type': 'integer'}}}

    other = replace(TEST_EXECUTION_CONTEXT, workspace_uuid='workspace-b')
    for context in (TEST_EXECUTION_CONTEXT, other):
        await connector.require_workspace_context(context)
        assert await connector.rag_on_kb_create(engine, 'kb', {'model': 'local'}) == {'model': 'local'}
        doc = {'kb_id': 'kb', 'document_id': 'doc', 'text': context.workspace_uuid}
        assert await connector.call_rag_ingest(engine, doc) == {'status': 'success'}

    # The active task last selected B. An explicit request for A must not inherit it.
    query = {'kb_id': 'kb', 'query': 'workspace'}

    async def search(context):
        response = await connector.call_rag_retrieve(engine, query, context=context)
        return [(hit['id'], hit['content'][0]['text']) for hit in response['results']]

    assert await search(TEST_EXECUTION_CONTEXT) == [('doc', 'workspace-a')]
    await connector.require_workspace_context(TEST_EXECUTION_CONTEXT)
    assert await connector.call_rag_delete_document(engine, 'doc', 'kb') is True
    assert await search(TEST_EXECUTION_CONTEXT) == []
    assert await connector.rag_on_kb_delete(engine, 'kb') == {'status': 'ok'}
    assert await search(other) == [('doc', 'workspace-b')]


def message_event():
    query = text_query('hello')
    object.__setattr__(query, '_execution_context', TEST_EXECUTION_CONTEXT)
    return PersonMessageReceived(
        query=query,
        launcher_type=query.launcher_type.value,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        message_event=query.message_event,
        message_chain=query.message_chain,
    )


async def test_empty_event_selection_still_validates_workspace_without_runtime(connector, plugin_db):
    incoming = message_event()
    del connector.handler
    returned = await connector.emit_event(incoming, bound_plugins=[])
    assert returned.event.query is incoming.query
    assert returned._emitted_plugins == returned._response_sources == []
    assert not returned.is_prevented_default()
    assert not returned.is_prevented_postorder()

    placement = await plugin_db.get(WorkspaceExecutionState, 'workspace-a')
    placement.active_generation += 1
    await plugin_db.commit()
    with pytest.raises(WorkspaceGenerationMismatchError):
        await connector.emit_event(incoming, bound_plugins=[])


@pytest.mark.parametrize('batch_support', [True, False, None])
async def test_event_attribution_and_listener_order_survive_batch_negotiation(connector, plugin_db, batch_support):
    listener = installation('listener')
    plugin_db.add(listener)
    await plugin_db.commit()
    names = {listener.installation_uuid: 'listener', TEST_INSTALLATION_BINDING.installation_uuid: 'engine'}

    async def emit(action, binding, data):
        assert action == Action.EMIT_EVENT
        payload = data['event_context']
        assert payload['origin_attribution'] is True
        assert ('installation_bindings' in data) is bool(batch_support)
        frames = data.get('installation_bindings', [binding.model_dump()])
        scoped = [names[item['installation_uuid']] for item in frames]
        return {
            'event_context': payload,
            'emitted_plugins': scoped,
            'response_sources': [
                {'kind': 'reply_message_chain', 'plugin': {'author': 'author', 'name': name}} for name in scoped
            ],
        }

    if batch_support is None:
        del connector.handler.supports_event_batch
    else:
        connector.handler.supports_event_batch = batch_support
    connector.handler.respond = emit
    incoming = message_event()
    returned = await connector.emit_event(incoming, bound_plugins=['author/listener', 'author/engine'])
    assert returned.event.query is incoming.query
    assert returned._emitted_plugins == ['listener', 'engine']
    assert returned._response_sources == [
        {'kind': 'reply_message_chain', 'plugin': {'author': 'author', 'name': 'listener'}},
        {'kind': 'reply_message_chain', 'plugin': {'author': 'author', 'name': 'engine'}},
    ]


async def test_legacy_listener_can_stop_dispatch_without_reply_attribution(connector, plugin_db):
    listener = installation('listener')
    plugin_db.add(listener)
    await plugin_db.commit()

    async def stop(action, binding, data):
        assert action == Action.EMIT_EVENT
        assert binding.installation_uuid == listener.installation_uuid
        data['event_context']['is_prevent_postorder'] = True
        return {'event_context': data['event_context'], 'emitted_plugins': ['listener']}

    connector.handler.respond = stop
    incoming = message_event()
    returned = await connector.emit_event(incoming, bound_plugins=['author/listener', 'author/engine'])
    assert returned.is_prevented_postorder()
    assert not returned.is_prevented_default()
    assert returned.event.query is incoming.query
    assert 'query' not in returned.event.model_dump()
    assert returned._emitted_plugins == ['listener']
    assert returned._response_sources == []


async def test_diagnostic_delivery_is_targeted_and_best_effort(connector, plugin_db):
    other = installation('other')
    plugin_db.add(other)
    await plugin_db.commit()
    received = []

    async def reject(action, binding, data):
        received.append((action, binding.installation_uuid, data))
        raise RuntimeError('action not found')

    connector.handler.respond = reject
    diagnostic = {'code': 'response_delivery_failed', 'plugin': {'author': 'author', 'name': 'other'}}
    await connector.notify_plugin_diagnostic(diagnostic)
    connector.is_enable_plugin = False
    await connector.notify_plugin_diagnostic(diagnostic)
    assert received == [(Action.PLUGIN_DIAGNOSTIC, other.installation_uuid, diagnostic)]


async def test_config_receipt_matches_durable_settings_and_certified_worker(connector, plugin_db):
    row = await plugin_db.get(PluginSetting, ('workspace-a', 'author', 'engine'))
    row.install_info = {
        **row.install_info,
        '_artifact_storage': 'tenant_binary_storage_v1',
        '_certification': {
            'artifact_digest': TEST_INSTALLATION_BINDING.artifact_digest,
            'normalized_digest': 'b' * 64,
            'verification': 'valid',
            'certificate_runtime_profile': 'shared-runtime-v1',
            'certificate_component_model': 'stateless-v1',
            'certificate_id': 'ed25519:trusted-issuer',
            'runtime_profile': 'shared-runtime-v1',
            'admission_code': 'CERTIFIED_PLUGIN_SHARED_ELIGIBLE',
        },
    }
    await plugin_db.commit()
    connector.handler.activations.clear()

    for stale in ('previous-install:1', f'{row.installation_uuid}:0'):
        with pytest.raises(PluginConfigConflict):
            await connector.set_plugin_config('author', 'engine', {'setting': 'draft'}, expected_revision=stale)
    await plugin_db.refresh(row)
    assert (row.runtime_revision, row.config) == (1, {})
    assert not connector.handler.activations

    config = {'setting': 'saved'}
    receipt = await connector.set_plugin_config(
        'author', 'engine', config, expected_revision=f'{row.installation_uuid}:1'
    )
    await plugin_db.refresh(row)
    assert (row.runtime_revision, row.config) == (2, config)
    assert receipt == {'revision': f'{row.installation_uuid}:2'}
    other = await plugin_db.get(PluginSetting, ('workspace-b', 'author', 'engine'))
    assert (other.runtime_revision, other.config) == (1, {})
    updated = TEST_INSTALLATION_BINDING.model_copy(update={'runtime_revision': 2})
    assert connector.handler.activations == [(updated, True, PluginExecutionMode.SHARED_CERTIFIED)]
    assert connector.handler.has_installation_binding(updated, plugin_author='author', plugin_name='engine')


@pytest.mark.parametrize('competing_write', [False, True])
async def test_save_during_reconciliation_respects_any_intervening_edit(connector, plugin_db, competing_write):
    # Pause real workspace reconciliation while a new worker starts. An editor
    # can read the old revision, but must not publish it across reconciliation.
    incoming = installation('incoming')
    plugin_db.add(incoming)
    await plugin_db.commit()
    ready, resume, snapshot = asyncio.Event(), asyncio.Event(), asyncio.Event()
    runtime = connector.handler
    dispatch = runtime.call_action

    async def start(action, data, **kwargs):
        binding = runtime.require_outbound_installation_context()
        if action == Action.APPLY_PLUGIN_INSTALLATION and binding.installation_uuid == incoming.installation_uuid:
            ready.set()
            await resume.wait()
        return await dispatch(action, data, **kwargs)

    async def save():
        try:
            return await connector.set_plugin_config(
                'author',
                'engine',
                {'setting': 'draft'},
                expected_revision=f'{TEST_INSTALLATION_BINDING.installation_uuid}:1',
            )
        except PluginConfigConflict:
            return 'conflict'

    runtime.call_action = start
    runtime.activations.clear()
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(connector.require_workspace_context(TEST_EXECUTION_CONTEXT))
        await ready.wait()
        # Observe the read transaction ending, without matching SQL or connector helpers.
        event.listen(plugin_db.bind.sync_engine, 'checkin', lambda *_: snapshot.set(), once=True)
        pending = tasks.create_task(save())
        await snapshot.wait()
        row = await plugin_db.get(PluginSetting, ('workspace-a', 'author', 'engine'))
        during_sync = row.runtime_revision, row.config
        if competing_write:
            row.runtime_revision = 2
            row.config = {'setting': 'winner'}
        await plugin_db.commit()
        resume.set()

    assert during_sync == (1, {})
    await plugin_db.refresh(row)
    applied = [
        binding.runtime_revision
        for binding, _, _ in runtime.activations
        if binding.installation_uuid == row.installation_uuid
    ]
    if competing_write:
        assert pending.result() == 'conflict'
        assert row.config == {'setting': 'winner'}
        assert applied == []
    else:
        assert pending.result() == {'revision': f'{row.installation_uuid}:2'}
        assert row.config == {'setting': 'draft'}
        assert applied == [2]
