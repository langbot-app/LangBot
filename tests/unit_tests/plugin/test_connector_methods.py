"""Unit tests for plugin connector methods.

Tests cover:
- list_plugins() with filtering and sorting
- list_knowledge_engines()
- RAG methods (ingest, retrieve, schema)
- Disabled plugin early returns
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from unittest.mock import AsyncMock, Mock
from importlib import import_module

from tests.factories import text_query
from langbot import __version__
from langbot_plugin.entities.io.context import InstallationBinding, PluginExecutionMode

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.application.plugin_capabilities import LEGACY_CAPABILITIES
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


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


def get_connector_module():
    """Lazy import to avoid circular import issues."""
    return import_module('langbot.pkg.plugin.connector')


def create_mock_app():
    """Create mock Application for testing."""
    mock_app = Mock()
    mock_app.logger = Mock()
    mock_app.instance_config = Mock()
    mock_app.instance_config.data = {'plugin': {'enable': True}}
    mock_app.persistence_mgr = AsyncMock()
    mock_app.persistence_mgr.execute_async = AsyncMock()
    mock_app.persistence_mgr.tenant_uow = None
    return mock_app


def create_mock_connector():
    """Create mock PluginRuntimeConnector instance for testing."""
    connector = get_connector_module()

    async def mock_disconnect_callback(conn):
        pass

    instance = connector.PluginRuntimeConnector(create_mock_app(), mock_disconnect_callback)
    instance._execution_context.set(TEST_EXECUTION_CONTEXT)
    instance._operation_bindings = AsyncMock(return_value=[TEST_INSTALLATION_BINDING])
    instance._target_binding = AsyncMock(return_value=TEST_INSTALLATION_BINDING)
    instance._load_workspace_settings = AsyncMock(return_value=[])
    instance._setting_for_plugin = AsyncMock(
        return_value=(
            TEST_EXECUTION_CONTEXT,
            PluginSetting(
                plugin_author='author',
                plugin_name='plugin',
                installation_uuid=TEST_INSTALLATION_BINDING.installation_uuid,
                enabled=True,
                permission_declaration=None,
                permission_grants=None,
                permission_snapshot={'workspace_operations': [], 'capabilities': sorted(LEGACY_CAPABILITIES)},
            ),
        )
    )
    instance.require_workspace_context = AsyncMock(side_effect=lambda context: context)
    instance._prepare_workspace_context = AsyncMock(return_value=(TEST_EXECUTION_CONTEXT, []))
    return instance


def configure_handler(connector, runtime_handler):
    runtime_handler.installation_scope = Mock(side_effect=lambda _binding: nullcontext())
    connector.handler = runtime_handler
    return runtime_handler


async def _collect_agent_results(connector, context):
    return [
        result
        async for result in connector.run_runner(
            'qa',
            'agent-runner',
            'default',
            context,
        )
    ]


class TestRunAgent:
    @pytest.mark.asyncio
    async def test_revalidates_trusted_execution_context(self):
        connector = create_mock_connector()
        connector._current_execution_context = AsyncMock(return_value=TEST_EXECUTION_CONTEXT)

        class RuntimeHandler:
            installation_scope = Mock(side_effect=lambda _binding: nullcontext())

            async def run_runner(self, *_args):
                yield {'type': 'run.completed'}

        configure_handler(connector, RuntimeHandler())

        results = await _collect_agent_results(
            connector,
            {'conversation': {'workspace_id': TEST_EXECUTION_CONTEXT.workspace_uuid}},
        )

        assert results == [{'type': 'run.completed'}]
        connector.require_workspace_context.assert_awaited_once_with(TEST_EXECUTION_CONTEXT)

    @pytest.mark.asyncio
    async def test_rejects_payload_workspace_mismatch(self):
        connector = create_mock_connector()
        connector._current_execution_context = AsyncMock(return_value=TEST_EXECUTION_CONTEXT)
        configure_handler(connector, AsyncMock())

        with pytest.raises(WorkspaceNotFoundError, match='Plugin resource not found'):
            await _collect_agent_results(
                connector,
                {'conversation': {'workspace_id': 'workspace-other'}},
            )

        connector.require_workspace_context.assert_not_awaited()


class TestListPlugins:
    """Tests for list_plugins method."""

    @pytest.mark.asyncio
    async def test_returns_empty_when_plugin_disabled(self):
        """Test returns empty list when plugin system disabled."""
        connector_module = get_connector_module()

        async def mock_disconnect(conn):
            pass

        mock_app = create_mock_app()
        mock_app.instance_config.data = {'plugin': {'enable': False}}

        connector = connector_module.PluginRuntimeConnector(mock_app, mock_disconnect)

        result = await connector.list_plugins()

        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_while_runtime_is_disconnected(self):
        connector = create_mock_connector()

        result = await connector.list_plugins()

        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_after_managed_transport_disconnects(self):
        connector = create_mock_connector()
        connector.handler = AsyncMock()
        connector._transport_task = Mock()

        result = await connector.list_plugins()

        assert result == []
        connector.handler.list_plugins.assert_not_called()

    @pytest.mark.asyncio
    async def test_calls_handler_list_plugins(self):
        """Test that handler.list_plugins is called."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.list_plugins = AsyncMock(
            return_value=[{'manifest': {'manifest': {'metadata': {'author': 'test', 'name': 'plugin'}}}}]
        )

        result = await connector.list_plugins()

        connector.handler.list_plugins.assert_called_once()
        assert result == [
            {
                'manifest': {'manifest': {'metadata': {'author': 'test', 'name': 'plugin'}}},
                'tombstone': None,
                'compatibility': {'status': 'unspecified', 'current': __version__, 'min': None, 'max': None},
            }
        ]
        connector._load_workspace_settings.assert_any_await(TEST_EXECUTION_CONTEXT)
        assert all(
            awaited.args == (TEST_EXECUTION_CONTEXT,) for awaited in connector._load_workspace_settings.await_args_list
        )

    @pytest.mark.asyncio
    async def test_filters_by_component_kinds(self):
        """Test that plugins are filtered by component kinds."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.list_plugins = AsyncMock(
            return_value=[
                {
                    'manifest': {'manifest': {'metadata': {'author': 'a', 'name': 'p1'}}},
                    'components': [{'manifest': {'manifest': {'kind': 'Command'}}}],
                    'debug': False,
                },
                {
                    'manifest': {'manifest': {'metadata': {'author': 'b', 'name': 'p2'}}},
                    'components': [{'manifest': {'manifest': {'kind': 'Tool'}}}],
                    'debug': False,
                },
            ]
        )

        result = await connector.list_plugins(component_kinds=['Command'])

        assert len(result) == 1
        assert result[0]['manifest']['manifest']['metadata']['name'] == 'p1'

    @pytest.mark.asyncio
    async def test_sorts_debug_plugins_first(self):
        """Test that debug plugins are sorted first."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.list_plugins = AsyncMock(
            return_value=[
                {
                    'manifest': {'manifest': {'metadata': {'author': 'a', 'name': 'normal'}}},
                    'components': [],
                    'debug': False,
                },
                {
                    'manifest': {'manifest': {'metadata': {'author': 'b', 'name': 'debug'}}},
                    'components': [],
                    'debug': True,
                },
            ]
        )
        connector.ap.persistence_mgr.execute_async = AsyncMock(return_value=Mock(__iter__=lambda self: iter([])))

        result = await connector.list_plugins()

        # Debug plugin should be first
        assert result[0]['debug'] is True


class TestPluginDiagnostics:
    @pytest.mark.asyncio
    async def test_prevent_postorder_stops_later_installations_and_restores_query(self):
        from langbot_plugin.api.entities.events import PersonMessageReceived

        connector = create_mock_connector()
        query = text_query('hello')
        event = PersonMessageReceived(
            query=query,
            launcher_type=query.launcher_type.value,
            launcher_id=query.launcher_id,
            sender_id=query.sender_id,
            message_event=query.message_event,
            message_chain=query.message_chain,
        )
        second_binding = TEST_INSTALLATION_BINDING.model_copy(
            update={
                'installation_uuid': '00000000-0000-4000-8000-000000000002',
            }
        )
        connector._operation_bindings = AsyncMock(return_value=[TEST_INSTALLATION_BINDING, second_binding])

        async def stop_following_plugins(event_context, include_plugins=None):
            event_context['is_prevent_postorder'] = True
            return {'event_context': event_context, 'emitted_plugins': ['first']}

        runtime_handler = configure_handler(connector, Mock())
        runtime_handler.emit_event = AsyncMock(side_effect=stop_following_plugins)

        returned = await connector.emit_event(event)

        runtime_handler.emit_event.assert_awaited_once()
        assert returned.is_prevented_postorder()
        assert not returned.is_prevented_default()
        assert returned.event.query is query
        assert 'query' not in returned.event.model_dump()
        assert returned._emitted_plugins == ['first']

    @pytest.mark.asyncio
    async def test_query_events_opt_in_to_origin_attribution(self):
        """New Hosts accept origin_query_uuid; the flag tells the SDK it may send it."""
        from langbot_plugin.api.entities.events import PersonMessageReceived

        connector = create_mock_connector()
        query = text_query('hello')
        event = PersonMessageReceived(
            query=query,
            launcher_type=query.launcher_type.value,
            launcher_id=query.launcher_id,
            sender_id=query.sender_id,
            message_event=query.message_event,
            message_chain=query.message_chain,
        )
        connector._operation_bindings = AsyncMock(return_value=[TEST_INSTALLATION_BINDING])
        sent: list[dict] = []

        async def capture(event_context, include_plugins=None):
            sent.append(dict(event_context))
            return {'event_context': event_context, 'emitted_plugins': []}

        runtime_handler = configure_handler(connector, Mock())
        runtime_handler.emit_event = AsyncMock(side_effect=capture)

        returned = await connector.emit_event(event)

        assert sent[0]['origin_attribution'] is True
        assert returned.event.query is query

    @pytest.mark.asyncio
    async def test_emit_event_preserves_response_sources(self):
        connector = create_mock_connector()
        query = text_query('hello')
        event = query.message_event
        object.__setattr__(event, 'query', query)
        connector_module = get_connector_module()
        original_from_event = connector_module.context.EventContext.from_event
        original_model_validate = connector_module.context.EventContext.model_validate
        response_sources = [
            {
                'kind': 'reply_message_chain',
                'plugin': {'author': 'tester', 'name': 'demo'},
            }
        ]

        async def emit_event_response(event_context, include_plugins=None):
            return {
                'event_context': event_context,
                'emitted_plugins': [],
                'response_sources': response_sources,
            }

        configure_handler(connector, AsyncMock())
        connector.handler.emit_event = AsyncMock(side_effect=emit_event_response)

        fake_event_ctx = Mock()
        event_dump = event.model_dump()
        event_dump['event_name'] = 'FriendMessage'
        fake_event_ctx.model_dump.return_value = {
            'query_id': query.query_id,
            'eid': 0,
            'event_name': 'FriendMessage',
            'event': event_dump,
            'is_prevent_default': False,
            'is_prevent_postorder': False,
        }
        connector_module.context.EventContext.from_event = Mock(return_value=fake_event_ctx)
        parsed_event_ctx = Mock()
        connector_module.context.EventContext.model_validate = Mock(return_value=parsed_event_ctx)
        try:
            event_ctx = await connector.emit_event(event)
        finally:
            connector_module.context.EventContext.from_event = original_from_event
            connector_module.context.EventContext.model_validate = original_model_validate

        assert event_ctx is parsed_event_ctx
        assert event_ctx._response_sources == response_sources

    @pytest.mark.asyncio
    async def test_emit_event_leaves_response_sources_absent_for_old_runtime(self):
        connector = create_mock_connector()
        query = text_query('hello')
        event = query.message_event
        object.__setattr__(event, 'query', query)
        connector_module = get_connector_module()
        original_from_event = connector_module.context.EventContext.from_event
        original_model_validate = connector_module.context.EventContext.model_validate

        async def emit_event_response(event_context, include_plugins=None):
            return {
                'event_context': event_context,
                'emitted_plugins': [
                    {'manifest': {'metadata': {'author': 'tester', 'name': 'demo'}}},
                ],
            }

        configure_handler(connector, AsyncMock())
        connector.handler.emit_event = AsyncMock(side_effect=emit_event_response)

        fake_event_ctx = Mock()
        event_dump = event.model_dump()
        event_dump['event_name'] = 'FriendMessage'
        fake_event_ctx.model_dump.return_value = {
            'query_id': query.query_id,
            'eid': 0,
            'event_name': 'FriendMessage',
            'event': event_dump,
            'is_prevent_default': False,
            'is_prevent_postorder': False,
        }
        connector_module.context.EventContext.from_event = Mock(return_value=fake_event_ctx)
        parsed_event_ctx = Mock()
        connector_module.context.EventContext.model_validate = Mock(return_value=parsed_event_ctx)
        try:
            event_ctx = await connector.emit_event(event)
        finally:
            connector_module.context.EventContext.from_event = original_from_event
            connector_module.context.EventContext.model_validate = original_model_validate

        assert event_ctx._response_sources == []
        assert event_ctx._emitted_plugins == [
            {'manifest': {'metadata': {'author': 'tester', 'name': 'demo'}}},
        ]

    @pytest.mark.asyncio
    async def test_notify_plugin_diagnostic_skips_when_disabled(self):
        connector_module = get_connector_module()

        async def mock_disconnect(conn):
            pass

        mock_app = create_mock_app()
        mock_app.instance_config.data = {'plugin': {'enable': False}}
        connector = connector_module.PluginRuntimeConnector(mock_app, mock_disconnect)
        configure_handler(connector, AsyncMock())

        await connector.notify_plugin_diagnostic({'code': 'response_delivery_failed'})

        connector.handler.notify_plugin_diagnostic.assert_not_called()

    @pytest.mark.asyncio
    async def test_notify_plugin_diagnostic_is_best_effort(self):
        connector = create_mock_connector()
        configure_handler(connector, AsyncMock())
        connector.handler.notify_plugin_diagnostic = AsyncMock(side_effect=RuntimeError('action not found'))

        await connector.notify_plugin_diagnostic({'code': 'response_delivery_failed'})

        connector.handler.notify_plugin_diagnostic.assert_awaited_once()
        connector.ap.logger.debug.assert_called_once()


class TestListKnowledgeEngines:
    """Tests for list_knowledge_engines method."""

    @pytest.mark.asyncio
    async def test_returns_empty_when_plugin_disabled(self):
        """Test returns empty list when plugin system disabled."""
        connector_module = get_connector_module()

        async def mock_disconnect(conn):
            pass

        mock_app = create_mock_app()
        mock_app.instance_config.data = {'plugin': {'enable': False}}

        connector = connector_module.PluginRuntimeConnector(mock_app, mock_disconnect)

        result = await connector.list_knowledge_engines()

        assert result == []

    @pytest.mark.asyncio
    async def test_calls_handler_list_knowledge_engines(self):
        """Test that handler method is called."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.list_knowledge_engines = AsyncMock(
            return_value=[{'plugin_id': 'author/engine', 'name': 'Engine'}]
        )

        result = await connector.list_knowledge_engines()

        connector.handler.list_knowledge_engines.assert_called_once()
        assert result == [{'plugin_id': 'author/engine', 'name': 'Engine'}]

    @pytest.mark.asyncio
    async def test_returns_empty_while_runtime_is_disconnected(self):
        connector = create_mock_connector()

        assert await connector.list_knowledge_engines() == []


class TestRAGMethods:
    """Tests for RAG-related methods."""

    @pytest.mark.asyncio
    async def test_call_rag_ingest(self):
        """Test call_rag_ingest calls handler with parsed plugin ID."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.rag_ingest_document = AsyncMock(return_value={'status': 'success'})

        result = await connector.call_rag_ingest('author/engine', {'file': 'test.pdf'})

        connector.handler.rag_ingest_document.assert_called_once_with('author', 'engine', {'file': 'test.pdf'})
        assert result['status'] == 'success'

    @pytest.mark.asyncio
    async def test_call_rag_retrieve(self):
        """Test call_rag_retrieve calls handler."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.retrieve_knowledge = AsyncMock(
            return_value={
                'results': [
                    {'id': 'doc1', 'content': [{'type': 'text', 'text': 'test'}], 'metadata': {}, 'distance': 0.1}
                ]
            }
        )

        result = await connector.call_rag_retrieve('author/engine', {'query': 'test'}, context=TEST_EXECUTION_CONTEXT)

        connector.handler.retrieve_knowledge.assert_called_once_with('author', 'engine', '', {'query': 'test'})
        assert result == {
            'results': [
                {
                    'id': 'doc1',
                    'content': [{'type': 'text', 'text': 'test'}],
                    'metadata': {},
                    'distance': 0.1,
                }
            ]
        }

    @pytest.mark.asyncio
    async def test_get_rag_creation_schema(self):
        """Test get_rag_creation_schema calls handler."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.get_rag_creation_schema = AsyncMock(return_value={'properties': {'name': {'type': 'string'}}})

        result = await connector.get_rag_creation_schema('author/engine')

        connector.handler.get_rag_creation_schema.assert_called_once_with('author', 'engine')
        assert result == {'properties': {'name': {'type': 'string'}}}

    @pytest.mark.asyncio
    async def test_get_rag_retrieval_schema(self):
        """Test get_rag_retrieval_schema calls handler."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.get_rag_retrieval_schema = AsyncMock(
            return_value={'properties': {'top_k': {'type': 'integer'}}}
        )

        result = await connector.get_rag_retrieval_schema('author/engine')

        connector.handler.get_rag_retrieval_schema.assert_called_once_with('author', 'engine')
        assert result == {'properties': {'top_k': {'type': 'integer'}}}

    @pytest.mark.asyncio
    async def test_rag_on_kb_create(self):
        """Test rag_on_kb_create calls handler."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.rag_on_kb_create = AsyncMock(return_value={'status': 'ok'})

        await connector.rag_on_kb_create('author/engine', 'kb-uuid', {'model': 'test'})

        connector.handler.rag_on_kb_create.assert_called_once_with('author', 'engine', 'kb-uuid', {'model': 'test'})

    @pytest.mark.asyncio
    async def test_rag_on_kb_delete(self):
        """Test rag_on_kb_delete calls handler."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.rag_on_kb_delete = AsyncMock(return_value={'status': 'ok'})

        await connector.rag_on_kb_delete('author/engine', 'kb-uuid')

        connector.handler.rag_on_kb_delete.assert_called_once_with('author', 'engine', 'kb-uuid')

    @pytest.mark.asyncio
    async def test_call_rag_delete_document(self):
        """Test call_rag_delete_document calls handler."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.rag_delete_document = AsyncMock(return_value=True)

        result = await connector.call_rag_delete_document('author/engine', 'doc-uuid', 'kb-uuid')

        connector.handler.rag_delete_document.assert_called_once_with('author', 'engine', 'doc-uuid', 'kb-uuid')
        assert result is True


class TestRetrieveKnowledge:
    """Tests for retrieve_knowledge method."""

    @pytest.mark.asyncio
    async def test_returns_empty_results_when_plugin_disabled(self):
        """Test returns empty when plugin disabled."""
        connector_module = get_connector_module()

        async def mock_disconnect(conn):
            pass

        mock_app = create_mock_app()
        mock_app.instance_config.data = {'plugin': {'enable': False}}

        connector = connector_module.PluginRuntimeConnector(mock_app, mock_disconnect)

        result = await connector.retrieve_knowledge('author', 'engine', 'retriever', {})

        assert result == {'results': []}


class TestDisabledPluginEarlyReturns:
    """Tests for early returns when plugin system is disabled."""

    @pytest.mark.asyncio
    async def test_list_tools_returns_empty(self):
        """Test list_tools returns empty when disabled."""
        connector_module = get_connector_module()

        async def mock_disconnect(conn):
            pass

        mock_app = create_mock_app()
        mock_app.instance_config.data = {'plugin': {'enable': False}}

        connector = connector_module.PluginRuntimeConnector(mock_app, mock_disconnect)

        result = await connector.list_tools()

        assert result == []

    @pytest.mark.asyncio
    async def test_list_commands_returns_empty(self):
        """Test list_commands returns empty when disabled."""
        connector_module = get_connector_module()

        async def mock_disconnect(conn):
            pass

        mock_app = create_mock_app()
        mock_app.instance_config.data = {'plugin': {'enable': False}}

        connector = connector_module.PluginRuntimeConnector(mock_app, mock_disconnect)

        result = await connector.list_commands()

        assert result == []

    @pytest.mark.asyncio
    async def test_get_debug_info_returns_empty(self):
        """Test get_debug_info returns empty dict when disabled."""
        connector_module = get_connector_module()

        async def mock_disconnect(conn):
            pass

        mock_app = create_mock_app()
        mock_app.instance_config.data = {'plugin': {'enable': False}}

        connector = connector_module.PluginRuntimeConnector(mock_app, mock_disconnect)
        execution_context = connector_module.ExecutionContext(
            instance_uuid='instance-a',
            workspace_uuid='workspace-a',
            placement_generation=1,
        )

        result = await connector.get_debug_info(execution_context)

        assert result == {}


class TestGetPluginInfo:
    """Tests for get_plugin_info method."""

    @pytest.mark.asyncio
    async def test_restarting_worker_exposes_current_settings_without_claiming_readiness(self):
        connector = create_mock_connector()
        runtime = configure_handler(connector, AsyncMock())
        runtime.get_plugin_info.return_value = None
        original = connector._setting_for_plugin.return_value
        current = PluginSetting(
            plugin_author='author',
            plugin_name='plugin',
            installation_uuid=TEST_INSTALLATION_BINDING.installation_uuid,
            enabled=True,
            config={'depot': 'new'},
            install_source='local',
            install_info={'_manifest': {'metadata': {'author': 'author', 'name': 'plugin'}}, '_internal': 'private'},
            permission_snapshot=original[1].permission_snapshot,
        )
        connector._setting_for_plugin.side_effect = [original, (TEST_EXECUTION_CONTEXT, current)]
        result = await connector.get_plugin_info('author', 'plugin')
        assert result['status'] == 'unmounted'
        assert result['enabled'] is True
        assert result['plugin_config'] == {'depot': 'new'}
        assert result['components'] == []
        assert result['manifest']['manifest'] == current.install_info['_manifest']
        assert result['install_info'] == {}
        assert not result['permission_status']['pending_confirmation']
        runtime.get_plugin_info.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_uninstall_during_runtime_lookup_does_not_resurrect_the_installation(self):
        connector = create_mock_connector()
        runtime = configure_handler(connector, AsyncMock())
        runtime.get_plugin_info.return_value = None
        original = connector._setting_for_plugin.return_value
        original[1].install_info = {'_manifest': {'metadata': {'name': 'plugin'}}}
        connector._setting_for_plugin.side_effect = [
            original,
            get_connector_module().PluginNotInstalledError('removed'),
        ]
        assert await connector.get_plugin_info('author', 'plugin') is None
        assert connector._setting_for_plugin.await_count == 2

    @pytest.mark.asyncio
    async def test_missing_runtime_without_a_recorded_manifest_stays_missing(self):
        connector = create_mock_connector()
        runtime = configure_handler(connector, AsyncMock())
        runtime.get_plugin_info.return_value = None
        assert await connector.get_plugin_info('author', 'plugin') is None

    @pytest.mark.asyncio
    async def test_runtime_error_is_not_reported_as_a_restart(self):
        connector = create_mock_connector()
        runtime = configure_handler(connector, AsyncMock())
        runtime.get_plugin_info.side_effect = TimeoutError('no response')
        with pytest.raises(TimeoutError, match='no response'):
            await connector.get_plugin_info('author', 'plugin')

    @pytest.mark.asyncio
    async def test_calls_handler_get_plugin_info(self):
        """Test that handler.get_plugin_info is called."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        manifest = {'manifest': {'metadata': {'name': 'plugin'}}}
        connector.handler.get_plugin_info = AsyncMock(return_value={'manifest': manifest})

        result = await connector.get_plugin_info('author', 'plugin')

        connector.handler.get_plugin_info.assert_called_once_with('author', 'plugin')
        assert result == {
            'manifest': manifest,
            'compatibility': {'status': 'unspecified', 'current': __version__, 'min': None, 'max': None},
            'permission_status': {'compatibility_mode': True, 'pending_confirmation': False},
        }

    @pytest.mark.asyncio
    async def test_pending_installation_info_does_not_contact_runtime(self):
        connector = create_mock_connector()
        configure_handler(connector, AsyncMock())
        setting = PluginSetting(
            plugin_author='author',
            plugin_name='plugin',
            installation_uuid=TEST_INSTALLATION_BINDING.installation_uuid,
            enabled=False,
            config={},
            install_info={'_manifest': {'metadata': {'author': 'author', 'name': 'plugin'}}},
            permission_declaration={'workspace_operations': [], 'capabilities': []},
            permission_grants={},
            permission_snapshot=None,
        )
        connector._setting_for_plugin.return_value = (TEST_EXECUTION_CONTEXT, setting)

        result = await connector.get_plugin_info('author', 'plugin')

        assert result['status'] == 'pending_confirmation'
        assert result['permission_status'] == {'compatibility_mode': False, 'pending_confirmation': True}
        connector._target_binding.assert_not_awaited()
        connector.handler.get_plugin_info.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_none_when_plugin_is_not_installed(self):
        connector = create_mock_connector()
        configure_handler(connector, AsyncMock())
        connector._setting_for_plugin = AsyncMock(
            side_effect=ValueError('Plugin author/plugin is not installed in this Workspace')
        )

        result = await connector.get_plugin_info('author', 'plugin')

        assert result is None
        connector.handler.get_plugin_info.assert_not_awaited()


class TestSetPluginConfig:
    """Tests for set_plugin_config method."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('expected', ['previous-install:1', 'current:0', 'current:1'])
    async def test_stale_editor_or_lost_update_never_restarts_the_runtime(self, expected):
        connector = create_mock_connector()
        runtime = configure_handler(connector, AsyncMock())
        connector._setting_for_plugin.return_value = (
            TEST_EXECUTION_CONTEXT,
            SimpleNamespace(
                installation_uuid='current',
                runtime_revision=1,
                install_info={},
            ),
        )
        execute = AsyncMock(return_value=SimpleNamespace(rowcount=0))
        connector.ap.persistence_mgr.execute_async = execute
        with pytest.raises(get_connector_module().PluginConfigConflict):
            await connector.set_plugin_config('author', 'plugin', {'setting': 'draft'}, expected_revision=expected)
        assert execute.await_count == (1 if expected == 'current:1' else 0)
        runtime.apply_plugin_installation.assert_not_called()
        runtime.register_installation_binding.assert_not_called()

    @pytest.mark.asyncio
    async def test_config_write_waits_for_inflight_workspace_snapshot(self):
        connector = create_mock_connector()
        configure_handler(connector, AsyncMock())
        read = asyncio.Event()

        async def snapshot(*_):
            read.set()
            return TEST_EXECUTION_CONTEXT, SimpleNamespace(
                installation_uuid='current', runtime_revision=1, install_info={}, tombstoned_at=True
            )

        connector._setting_for_plugin = snapshot
        execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
        connector.ap.persistence_mgr.execute_async = execute
        # Model _synchronize_workspace between reading settings and registering
        # the old binding. The write must not overtake that registration.
        async with connector._state_lock:
            save = asyncio.create_task(
                connector.set_plugin_config('author', 'plugin', {}, expected_revision='current:1')
            )
            await asyncio.wait_for(read.wait(), timeout=2)
            writes_during_sync = execute.await_count
        assert await asyncio.wait_for(save, timeout=2) == {'revision': 'current:2'}
        assert writes_during_sync == 0
        execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_updates_revision_then_applies_desired_state(self):
        """Config changes are fenced by a new runtime revision."""
        get_connector_module()
        connector = create_mock_connector()
        connector.ap.deployment.mode = 'cloud'

        configure_handler(connector, AsyncMock())
        connector.handler.register_installation_binding = Mock()
        connector.handler.apply_plugin_installation = AsyncMock(return_value={'state': 'running'})
        setting = SimpleNamespace(
            installation_uuid=TEST_INSTALLATION_BINDING.installation_uuid,
            runtime_revision=1,
            artifact_digest=TEST_INSTALLATION_BINDING.artifact_digest,
            enabled=True,
            install_info={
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
            },
        )
        connector._setting_for_plugin = AsyncMock(return_value=(TEST_EXECUTION_CONTEXT, setting))
        connector.ap.persistence_mgr.execute_async = AsyncMock(return_value=SimpleNamespace(rowcount=1))

        await connector.set_plugin_config('author', 'plugin', {'setting': 'value'})
        assert not connector._state_lock.locked()

        applied_binding = connector.handler.apply_plugin_installation.await_args.args[0]
        assert applied_binding.runtime_revision == 2
        assert applied_binding.installation_uuid == TEST_INSTALLATION_BINDING.installation_uuid
        connector.handler.register_installation_binding.assert_called_once_with(
            applied_binding,
            plugin_author='author',
            plugin_name='plugin',
        )
        connector.handler.apply_plugin_installation.assert_awaited_once_with(
            applied_binding,
            artifact_package=None,
            enabled=True,
            execution_mode=PluginExecutionMode.SHARED_CERTIFIED,
        )


class TestPingPluginRuntime:
    """Tests for ping_plugin_runtime method."""

    @pytest.mark.asyncio
    async def test_raises_when_handler_not_set(self):
        """Test that exception is raised when handler not initialized."""
        get_connector_module()
        connector = create_mock_connector()

        # handler is not set
        with pytest.raises(Exception, match='Plugin runtime is not connected') as exc_info:
            await connector.ping_plugin_runtime()

        assert 'not connected' in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_calls_handler_ping(self):
        """Test that handler.ping is called."""
        get_connector_module()
        connector = create_mock_connector()

        configure_handler(connector, AsyncMock())
        connector.handler.ping = AsyncMock(return_value={'status': 'ok'})

        await connector.ping_plugin_runtime()

        connector.handler.ping.assert_called_once()


@pytest.mark.asyncio
async def test_empty_event_selection_keeps_workspace_preparation_and_query():
    from langbot_plugin.api.entities.events import PersonMessageReceived

    connector = create_mock_connector()
    runtime_handler = configure_handler(connector, Mock())
    runtime_handler.emit_event = AsyncMock()
    query = text_query('hello')
    event = PersonMessageReceived(
        query=query,
        launcher_type=query.launcher_type.value,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        message_event=query.message_event,
        message_chain=query.message_chain,
    )

    returned = await connector.emit_event(event, bound_plugins=[])

    connector._prepare_workspace_context.assert_awaited_once()
    connector._operation_bindings.assert_not_awaited()
    runtime_handler.emit_event.assert_not_awaited()
    assert returned.event.query is query
    assert returned._emitted_plugins == []
    assert returned._response_sources == []
    assert not returned.is_prevented_default()
    assert not returned.is_prevented_postorder()

    connector._prepare_workspace_context.side_effect = WorkspaceNotFoundError('Plugin resource not found')
    with pytest.raises(WorkspaceNotFoundError):
        await connector.emit_event(event, bound_plugins=[])
    runtime_handler.emit_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('batch_support', [True, False, None])
async def test_event_dispatch_negotiates_batch_and_retains_query(batch_support):
    from langbot_plugin.api.entities.events import PersonMessageReceived

    connector = create_mock_connector()
    runtime_handler = configure_handler(connector, Mock())
    runtime_handler.supports_event_batch = batch_support
    bindings = [
        TEST_INSTALLATION_BINDING,
        TEST_INSTALLATION_BINDING.model_copy(update={'installation_uuid': '00000000-0000-4000-8000-000000000002'}),
    ]
    connector._operation_bindings.return_value = bindings
    query = text_query('hello')
    event = PersonMessageReceived(
        query=query,
        launcher_type=query.launcher_type.value,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        message_event=query.message_event,
        message_chain=query.message_chain,
    )

    async def emit(event_context, include_plugins=None, **kwargs):
        if batch_support is True:
            assert kwargs == {'installation_bindings': bindings}
        else:
            assert kwargs == {}
        return {
            'event_context': event_context,
            'emitted_plugins': ['listener'],
            'response_sources': [{'kind': 'reply'}],
        }

    runtime_handler.emit_event = AsyncMock(side_effect=emit)
    returned = await connector.emit_event(event)
    count = 1 if batch_support is True else 2
    assert runtime_handler.emit_event.await_count == count
    assert returned.event.query is query
    assert returned._emitted_plugins == ['listener'] * count
    assert returned._response_sources == [{'kind': 'reply'}] * count
