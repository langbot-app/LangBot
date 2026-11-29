"""Characterize plugin API boundaries and run-scoped history access."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from langbot_plugin.api.definition.components.manifest import ComponentManifest
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
from langbot_plugin.entities.io.context import InstallationBinding
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes

from langbot.pkg.api.http.context import ExecutionContext


_CONTEXT = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
_BINDING = InstallationBinding(
    instance_uuid=_CONTEXT.instance_uuid,
    workspace_uuid=_CONTEXT.workspace_uuid,
    placement_generation=_CONTEXT.placement_generation,
    installation_uuid='00000000-0000-4000-8000-000000000001',
    runtime_revision=1,
    artifact_digest='a' * 64,
)


def _connector():
    from langbot.pkg.plugin.connector import PluginRuntimeConnector

    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        logger=Mock(),
        persistence_mgr=SimpleNamespace(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector._execution_context.set(_CONTEXT)
    return connector


def _session():
    return SimpleNamespace(
        instance_uuid=_CONTEXT.instance_uuid,
        workspace_uuid=_CONTEXT.workspace_uuid,
        placement_generation=_CONTEXT.placement_generation,
        bot_uuid='bot-a',
        launcher_type=LauncherTypes.PERSON,
        model_dump=lambda **_: {'workspace_uuid': _CONTEXT.workspace_uuid},
    )


@pytest.mark.asyncio
async def test_marketplace_skill_install_preserves_workspace_and_zip_boundary(monkeypatch: pytest.MonkeyPatch):
    connector = _connector()
    install = AsyncMock(return_value={'name': 'skill-a'})
    monkeypatch.setattr(
        'langbot.pkg.api.http.service.skill.SkillService.install_from_zip_upload',
        install,
    )

    await connector._install_skill_from_zip(_CONTEXT, b'zip-bytes', 'skill-a')

    install.assert_awaited_once_with(_CONTEXT, file_bytes=b'zip-bytes', filename='skill-a.zip')


@pytest.mark.asyncio
async def test_list_tools_delegates_to_each_bound_runtime_scope():
    connector = _connector()
    second_binding = _BINDING.model_copy(
        update={'installation_uuid': '00000000-0000-4000-8000-000000000002', 'artifact_digest': 'b' * 64}
    )
    connector._operation_bindings = AsyncMock(return_value=[_BINDING, second_binding])
    duplicate = ComponentManifest(
        owner='author/plugin',
        manifest={'kind': 'Tool', 'metadata': {'name': 'echo', 'label': {'en_US': 'Echo'}}, 'spec': {}},
        rel_path='components/echo.yaml',
    ).model_dump()
    first_only = ComponentManifest(
        owner='author/plugin',
        manifest={'kind': 'Tool', 'metadata': {'name': 'first', 'label': {'en_US': 'First'}}, 'spec': {}},
        rel_path='components/first.yaml',
    ).model_dump()
    second_only = ComponentManifest(
        owner='other/plugin',
        manifest={'kind': 'Tool', 'metadata': {'name': 'second', 'label': {'en_US': 'Second'}}, 'spec': {}},
        rel_path='components/second.yaml',
    ).model_dump()
    scopes = []

    def installation_scope(binding):
        scopes.append(binding)
        return nullcontext()

    runtime = SimpleNamespace(
        list_tools=AsyncMock(side_effect=[[duplicate, first_only], [duplicate, second_only]]),
        installation_scope=installation_scope,
    )
    connector.handler = runtime

    tools = await connector.list_tools()

    assert [(tool.owner, tool.metadata.name) for tool in tools] == [
        ('author/plugin', 'echo'),
        ('author/plugin', 'first'),
        ('other/plugin', 'second'),
    ]
    assert scopes == [_BINDING, second_binding]
    runtime.list_tools.assert_has_awaits([call(include_plugins=None), call(include_plugins=None)])


@pytest.mark.asyncio
async def test_handler_list_tools_filters_plugin_mcp_and_sandbox_grants(monkeypatch: pytest.MonkeyPatch):
    from langbot.pkg.plugin.handler import RuntimeConnectionHandler

    plugin_tool = ComponentManifest(
        owner='author/plugin',
        manifest={'kind': 'Tool', 'metadata': {'name': 'echo', 'label': {'en_US': 'Echo'}}, 'spec': {}},
        rel_path='components/echo.yaml',
    )
    connector = SimpleNamespace(
        require_workspace_context=AsyncMock(),
        list_tools=AsyncMock(return_value=[plugin_tool]),
    )
    tool_mgr = SimpleNamespace(
        get_resolved_tool_catalog=AsyncMock(
            return_value=[
                {'name': 'mcp-search', 'source': 'mcp'},
                {'name': 'sandbox-shell', 'source': 'builtin'},
                {'name': 'skill-search', 'source': 'skill'},
                {'name': 'hidden', 'source': 'plugin'},
            ]
        )
    )
    app = SimpleNamespace(
        logger=Mock(),
        persistence_mgr=SimpleNamespace(),
        plugin_connector=connector,
        tool_mgr=tool_mgr,
    )
    runtime_handler = RuntimeConnectionHandler(Mock(), AsyncMock(), app)
    runtime_handler._current_action_context.set(_BINDING)
    monkeypatch.setattr(
        'langbot.pkg.api.application.plugin_permissions.load_installation',
        AsyncMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setattr(
        'langbot.pkg.api.application.plugin_permissions.effective_grants',
        Mock(return_value={'capabilities': {'plugin_tools', 'mcp', 'sandbox'}}),
    )

    response = await runtime_handler._raw_actions[PluginToRuntimeAction.LIST_TOOLS.value]({})

    assert response.code == 0
    assert [item.get('name') for item in response.data['tools']] == [
        'echo',
        'mcp-search',
        'sandbox-shell',
        'skill-search',
    ]
    connector.require_workspace_context.assert_awaited_once_with(_CONTEXT)
    tool_mgr.get_resolved_tool_catalog.assert_awaited_once_with(
        _CONTEXT,
        include_mcp_resource_tools=True,
    )

    monkeypatch.setattr(
        'langbot.pkg.api.application.plugin_permissions.effective_grants',
        Mock(return_value={'capabilities': {'mcp', 'sandbox'}}),
    )
    response_without_plugin_grant = await runtime_handler._raw_actions[PluginToRuntimeAction.LIST_TOOLS.value]({})
    assert [item.get('name') for item in response_without_plugin_grant.data['tools']] == [
        'mcp-search',
        'sandbox-shell',
        'skill-search',
    ]
    connector.list_tools.assert_awaited_once()


@pytest.mark.asyncio
async def test_handler_secured_internal_stream_fences_identity_authorization_and_audit(
    monkeypatch: pytest.MonkeyPatch,
):
    from langbot.pkg.api.application.contracts import ApplicationAPIError, ApplicationAPIException
    from langbot.pkg.plugin import handler as handler_module
    from langbot.pkg.plugin.handler import RuntimeConnectionHandler

    active_binding = SimpleNamespace(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    app = SimpleNamespace(
        logger=Mock(),
        persistence_mgr=SimpleNamespace(),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=active_binding)),
    )
    runtime_handler = RuntimeConnectionHandler(Mock(), AsyncMock(), app)
    runtime_handler.register_installation_binding(_BINDING, plugin_author='author', plugin_name='plugin')
    runtime_handler._current_action_context.set(_BINDING)
    seen_payloads = []

    async def raw_stream(data):
        seen_payloads.append(data)
        yield handler_module.handler.ActionResponse.success({'chunk': data['value']})

    runtime_handler.actions['custom_stream'] = raw_stream
    runtime_handler._secure_plugin_actions()
    action = runtime_handler.actions['custom_stream']

    spoofed = [item async for item in action({'value': 1, 'caller_plugin_identity': 'evil/plugin'})]
    assert len(spoofed) == 1
    assert spoofed[0].code == 1
    assert 'does not match' in spoofed[0].message
    assert seen_payloads == []

    @asynccontextmanager
    async def audit_scope(*_args, **_kwargs):
        class Audit:
            def __init__(self):
                self.observed = []

            def observe(self, response):
                self.observed.append(response)

        audit = Audit()
        audits.append(audit)
        yield audit

    audits = []
    authorize = AsyncMock(side_effect=ApplicationAPIException(ApplicationAPIError('permission_denied', 'denied', 403)))
    monkeypatch.setattr('langbot.pkg.api.application.plugin_permissions.authorize_action', authorize)
    monkeypatch.setattr('langbot.pkg.api.application.plugin_audit.audit_action', audit_scope)
    denied = [item async for item in action({'value': 2})]
    assert denied[0].code == 1
    assert denied[0].message == 'denied'
    assert seen_payloads == []

    authorize.side_effect = None
    authorize.return_value = None
    allowed = [item async for item in action({'value': 3, 'workspace_uuid': 'spoofed'})]
    assert [item.data for item in allowed] == [{'chunk': 3}]
    assert seen_payloads == [{'value': 3, 'caller_plugin_identity': 'author/plugin'}]
    assert audits[0].observed == []
    assert audits[1].observed == allowed


@pytest.mark.asyncio
async def test_call_tool_fences_workspace_before_runtime_delegation():
    connector = _connector()
    connector.require_workspace_context = AsyncMock(return_value=_CONTEXT)
    connector._target_binding_for_component = AsyncMock(return_value=_BINDING)
    runtime = SimpleNamespace(
        call_tool=AsyncMock(return_value={'content': 'ok'}),
        installation_scope=lambda _binding: nullcontext(),
    )
    connector.handler = runtime

    result = await connector.call_tool('echo', {'value': 1}, _session(), 7, query_uuid='query-a')

    assert result == {'content': 'ok'}
    connector.require_workspace_context.assert_awaited_once_with(
        ExecutionContext(
            instance_uuid='instance-a',
            workspace_uuid='workspace-a',
            placement_generation=1,
            bot_uuid='bot-a',
            query_uuid='query-a',
        )
    )
    runtime.call_tool.assert_awaited_once_with(
        'echo', {'value': 1}, {'workspace_uuid': 'workspace-a'}, 7, query_uuid='query-a', include_plugins=None
    )


@pytest.mark.asyncio
async def test_call_tool_propagates_missing_workspace_and_does_not_call_runtime():
    connector = _connector()
    connector.require_workspace_context = AsyncMock(side_effect=ValueError('Workspace context is required'))
    connector.handler = SimpleNamespace(call_tool=AsyncMock())

    with pytest.raises(ValueError, match='Workspace context'):
        await connector.call_tool('echo', {}, _session(), 7)

    connector.handler.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_command_streams_real_command_returns_under_binding():
    connector = _connector()
    connector.require_workspace_context = AsyncMock(return_value=_CONTEXT)
    connector._target_binding_for_component = AsyncMock(return_value=_BINDING)

    async def command_stream(_payload, **_kwargs):
        yield {'text': 'first'}
        yield {'text': 'second'}

    runtime = SimpleNamespace(
        execute_command=command_stream,
        installation_scope=lambda _binding: nullcontext(),
    )
    connector.handler = runtime
    command = SimpleNamespace(
        command='echo',
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        query_uuid='query-a',
        model_dump=lambda **_: {'command': 'echo'},
    )

    values = [item async for item in connector.execute_command(command)]

    assert [item.text for item in values] == ['first', 'second']
    connector._target_binding_for_component.assert_awaited_once_with(
        'echo', component_kind='command', include_plugins=None
    )


@pytest.mark.asyncio
async def test_handler_list_tools_fails_closed_without_runtime_context():
    from langbot.pkg.plugin.handler import RuntimeConnectionHandler

    app = SimpleNamespace(logger=Mock(), persistence_mgr=SimpleNamespace())
    runtime_handler = RuntimeConnectionHandler(Mock(), AsyncMock(), app)
    runtime_handler._current_action_context.set(None)

    with pytest.raises(ValueError, match='trusted Workspace context'):
        await runtime_handler.actions[PluginToRuntimeAction.LIST_TOOLS.value]({})


@pytest.mark.asyncio
async def test_history_search_refreshes_image_metadata_inside_run_scope(monkeypatch: pytest.MonkeyPatch):
    from langbot.pkg.plugin import agent_pull_actions

    class ActionHost:
        def __init__(self):
            self.ap = SimpleNamespace(
                persistence_mgr=SimpleNamespace(get_db_engine=Mock(return_value=object())),
                logger=Mock(),
            )
            self.actions = {}

        def action(self, action):
            def register(fn):
                self.actions[action.value] = fn
                return fn

            return register

    host = ActionHost()
    agent_pull_actions.register(host)
    missing = await host.actions[PluginToRuntimeAction.HISTORY_SEARCH.value]({})
    assert missing.code == 1
    assert missing.message == 'run_id is required'

    session = {'authorization': {'conversation_id': 'conversation-a'}}
    items = [{'id': 'message-a', 'content': [{'type': 'image', 'url': 'stale'}]}]
    monkeypatch.setattr(agent_pull_actions, '_validate_agent_run_session', AsyncMock(return_value=(session, None)))
    monkeypatch.setattr(agent_pull_actions, '_resolve_run_conversation', Mock(return_value=('conversation-a', None)))
    monkeypatch.setattr(
        agent_pull_actions, '_run_scope_filters', Mock(return_value={'workspace_id': 'workspace-a', 'bot_id': 'bot-a'})
    )
    store = SimpleNamespace(search_transcript=AsyncMock(return_value=items))
    monkeypatch.setattr('langbot.pkg.agent.runner.transcript_store.TranscriptStore', Mock(return_value=store))
    refresh = AsyncMock()
    monkeypatch.setattr(agent_pull_actions, 'refresh_history_items', refresh)

    monkeypatch.setattr(agent_pull_actions, '_resolve_run_conversation', Mock(return_value=(None, None)))
    empty = await host.actions[PluginToRuntimeAction.HISTORY_SEARCH.value]({'run_id': 'run-a'})
    assert empty.code == 0
    assert empty.data['items'] == []

    monkeypatch.setattr(agent_pull_actions, '_resolve_run_conversation', Mock(return_value=('conversation-a', None)))
    response = await host.actions[PluginToRuntimeAction.HISTORY_SEARCH.value]({'run_id': 'run-a', 'query': 'image'})

    assert response.code == 0
    assert response.data['items'] == items
    refresh.assert_awaited_once_with(host.ap, 'workspace-a', 'bot-a', items)
