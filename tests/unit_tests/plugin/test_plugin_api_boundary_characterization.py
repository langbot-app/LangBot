"""Characterize plugin API boundaries and run-scoped history access."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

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
    connector._operation_bindings = AsyncMock(return_value=[_BINDING])
    runtime = SimpleNamespace(
        list_tools=AsyncMock(return_value=[]),
        installation_scope=lambda _binding: nullcontext(),
    )
    connector.handler = runtime

    assert await connector.list_tools() == []
    runtime.list_tools.assert_awaited_once_with(include_plugins=None)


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
    connector.require_workspace_context.assert_awaited_once()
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

    response = await host.actions[PluginToRuntimeAction.HISTORY_SEARCH.value]({'run_id': 'run-a', 'query': 'image'})

    assert response.code == 0
    assert response.data['items'] == items
    refresh.assert_awaited_once_with(host.ap, 'workspace-a', 'bot-a', items)
