from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot.pkg.api.mcp import server as mcp_server
from langbot.pkg.api.mcp.server import LangBotMCPServer


def _make_app() -> SimpleNamespace:
    app = SimpleNamespace()
    app.persistence_mgr = SimpleNamespace(tenant_scope=lambda workspace_uuid: nullcontext())
    app.instance_config = SimpleNamespace(data={'system': {'edition': 'community', 'instance_id': 'inst-1'}})
    app.ver_mgr = SimpleNamespace(get_current_version=lambda: 'test-version')
    app.bot_service = SimpleNamespace(
        get_bots=AsyncMock(return_value=[]),
        get_bot=AsyncMock(return_value={'uuid': 'bot-1'}),
        create_bot=AsyncMock(return_value='bot-1'),
        update_bot=AsyncMock(),
        delete_bot=AsyncMock(),
        list_event_route_statuses=AsyncMock(return_value={'routes': [], 'unmatched_events': [], 'stale_routes': []}),
    )
    app.pipeline_service = SimpleNamespace(
        get_pipelines=AsyncMock(return_value=[]),
        get_pipeline=AsyncMock(return_value={}),
        create_pipeline=AsyncMock(return_value='pipeline-1'),
        update_pipeline=AsyncMock(),
        delete_pipeline=AsyncMock(),
    )
    app.agent_service = SimpleNamespace(
        get_agents=AsyncMock(return_value=[]),
        get_agent=AsyncMock(return_value={}),
        create_agent=AsyncMock(return_value={'uuid': 'agent-1', 'kind': 'agent'}),
        update_agent=AsyncMock(),
        delete_agent=AsyncMock(),
    )
    app.llm_model_service = SimpleNamespace(
        get_llm_models=AsyncMock(return_value=[]),
        get_llm_model=AsyncMock(return_value={}),
    )
    app.embedding_models_service = SimpleNamespace(get_embedding_models=AsyncMock(return_value=[]))
    app.provider_service = SimpleNamespace(get_providers=AsyncMock(return_value=[]))
    app.knowledge_service = SimpleNamespace(
        get_knowledge_bases=AsyncMock(return_value=[]),
        get_knowledge_base=AsyncMock(return_value={}),
        retrieve_knowledge_base=AsyncMock(return_value=[]),
    )
    app.mcp_service = SimpleNamespace(get_mcp_servers=AsyncMock(return_value=[]))
    app.skill_service = SimpleNamespace(
        list_skills=AsyncMock(return_value=[]),
        get_skill=AsyncMock(return_value={}),
    )
    return app


@pytest.mark.asyncio
async def test_mcp_server_exposes_bot_event_route_tools():
    app = _make_app()
    server = LangBotMCPServer(app)

    tools = await server.mcp.list_tools()
    tool_names = {tool.name for tool in tools}

    assert 'list_bot_event_route_statuses' in tool_names
    assert 'test_bot_event_route' not in tool_names
    assert 'list_processors' in tool_names
    assert 'list_agents' not in tool_names
    assert 'get_workspace_message_language' in tool_names
    language_tool = next(tool for tool in tools if tool.name == 'set_workspace_message_language')
    assert set(language_tool.inputSchema['properties']['language']['enum']) == {
        'en_US',
        'zh_Hans',
        'zh_Hant',
        'ja_JP',
        'es_ES',
        'ru_RU',
        'th_TH',
        'vi_VN',
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('filters', [{}, {'bot_ids': ['bot-1'], 'user_query': 'Alice'}, {'is_active': True}])
async def test_monitoring_sessions_accept_only_conversation_filters(monkeypatch, filters):
    app = _make_app()
    context = SimpleNamespace(workspace_uuid='workspace-1')
    monkeypatch.setattr(mcp_server, 'get_request_context', lambda: context)
    server = LangBotMCPServer(app)
    server.application_api.execute = AsyncMock(return_value={'items': [], 'total': 0})

    await server.mcp.call_tool('get_monitoring_sessions', filters)
    expected = server.application_api.operation('monitoring.sessions').input_type.model_validate(filters).model_dump()
    server.application_api.execute.assert_awaited_once_with('monitoring.sessions', context, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'tool,operation,args',
    [
        ('get_workspace_sandbox', 'get', {'refresh': True}),
        ('set_workspace_sandbox', 'update', {'backend': 'docker', 'e2b': None, 'limits': None}),
        (
            'set_workspace_sandbox',
            'update',
            {'backend': 'docker', 'nsjail_skill_revisions': {'orders': 'sha256:' + 'a' * 64}},
        ),
        ('set_workspace_sandbox', 'update', {'backend': 'docker', 'nsjail_skill_revisions': {}}),
        ('check_workspace_sandbox', 'check', {'e2b': None}),
        ('test_workspace_sandbox', 'test', {'e2b': None}),
    ],
)
async def test_sandbox_mcp_uses_application_boundary(monkeypatch, tool, operation, args):
    app = _make_app()
    context = SimpleNamespace(workspace_uuid='workspace-1')
    monkeypatch.setattr(mcp_server, 'get_request_context', lambda: context)
    server = LangBotMCPServer(app)
    server.application_api.execute = AsyncMock(return_value={'backend': 'docker'})
    await server.mcp.call_tool(tool, args)
    expected = args
    if operation == 'update':
        # Older callers omit the grant: None preserves it, whereas an empty map revokes it.
        expected = {'e2b': None, 'limits': None, 'nsjail_skill_revisions': None, **args}
    server.application_api.execute.assert_awaited_once_with('workspace.sandbox.' + operation, context, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize('host', ['cloud.langbot.app', '192.168.1.20:5300', 'langbot.example.com:443'])
async def test_mcp_http_app_accepts_non_localhost_host_header(host):
    """Public/LAN/proxied hosts must not be rejected with 421 Invalid Host header."""
    import httpx

    server = LangBotMCPServer(_make_app())
    asgi = server.streamable_http_app()
    async with server.session_manager.run():
        transport = httpx.ASGITransport(app=asgi)
        async with httpx.AsyncClient(transport=transport, base_url=f'https://{host}') as client:
            response = await client.post(
                '/mcp',
                headers={
                    'Host': host,
                    'Origin': f'https://{host}',
                    'Accept': 'application/json, text/event-stream',
                    'Content-Type': 'application/json',
                },
                json={
                    'jsonrpc': '2.0',
                    'id': 1,
                    'method': 'initialize',
                    'params': {
                        'protocolVersion': '2025-03-26',
                        'capabilities': {},
                        'clientInfo': {'name': 'host-probe', 'version': '0'},
                    },
                },
            )
    assert response.status_code == 200, response.text
    assert response.json()['result']['serverInfo']['name'] == 'LangBot'
