"""MCP registration stays derived from ApplicationAPI operation contracts."""

from __future__ import annotations

import base64
import copy
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from langbot.pkg.api.application import ApplicationAPI
from langbot.pkg.api.mcp import server as mcp_server
from langbot.pkg.api.mcp.declarative import MCP_EXPOSURES
from langbot.pkg.api.mcp.server import LangBotMCPServer


def _app() -> SimpleNamespace:
    return SimpleNamespace(
        persistence_mgr=SimpleNamespace(tenant_scope=lambda _: nullcontext()),
        instance_config=SimpleNamespace(data={'system': {'edition': 'community', 'instance_id': 'test'}}),
        ver_mgr=SimpleNamespace(get_current_version=lambda: 'test'),
    )


@pytest.mark.asyncio
async def test_exposure_allowlist_reuses_operation_input_schema(monkeypatch):
    app = _app()
    server = LangBotMCPServer(app)
    monkeypatch.setattr(mcp_server.usage, 'inc', lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_server, 'get_request_context', lambda: SimpleNamespace(workspace_uuid='workspace'))
    calls = []

    async def execute(operation_id, payload):
        calls.append((operation_id, payload))
        return [{'uuid': 'bot-1'}]

    monkeypatch.setattr(server, 'execute_operation', execute)
    tool = next(item for item in await server.mcp.list_tools() if item.name == 'list_bots')
    expected = app.application_api.operation('bot.list').input_type.model_json_schema()
    assert 'include_secret' not in tool.inputSchema['properties']
    assert tool.inputSchema['properties'] == {
        name: value for name, value in expected['properties'].items() if name != 'include_secret'
    }
    assert await server.mcp.call_tool('list_bots', {})
    assert calls == [('bot.list', {})]


@pytest.mark.asyncio
async def test_hidden_fields_are_rejected_before_direct_invocation(monkeypatch):
    app = _app()
    server = LangBotMCPServer(app)
    monkeypatch.setattr(mcp_server.usage, 'inc', lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_server, 'get_request_context', lambda: SimpleNamespace(workspace_uuid='workspace'))

    async def unexpected_execute(*args, **kwargs):
        raise AssertionError('hidden fields must be rejected before execution')

    monkeypatch.setattr(server, 'execute_operation', unexpected_execute)
    with pytest.raises(Exception, match='hidden operation fields'):
        await server.mcp._tool_manager._tools['list_bots'].fn(include_secret=True)


@pytest.mark.asyncio
async def test_default_factory_values_are_created_per_call(monkeypatch):
    app = _app()
    server = LangBotMCPServer(app)
    monkeypatch.setattr(mcp_server.usage, 'inc', lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_server, 'get_request_context', lambda: SimpleNamespace(workspace_uuid='workspace'))
    seen = []

    async def execute(operation_id, payload):
        assert operation_id == 'plugin.permissions.update'
        seen.append(server.application_api.operation(operation_id).input_type.model_validate(payload).model_dump())
        return {'ok': True}

    monkeypatch.setattr(server, 'execute_operation', execute)
    for _ in range(2):
        await server.mcp.call_tool('revoke_plugin_permissions', {'author': 'acme', 'plugin_name': 'demo'})

    assert seen[0]['workspace_operations'] == []
    assert seen[1]['workspace_operations'] == []
    assert seen[0]['workspace_operations'] is not seen[1]['workspace_operations']


def test_every_declared_exposure_is_registered_in_the_application_catalog():
    app = _app()
    api = ApplicationAPI(app)
    assert len({item.tool_name for item in MCP_EXPOSURES}) == len(MCP_EXPOSURES)
    declared = {item.operation_id for item in MCP_EXPOSURES}
    assert declared <= api._operations.keys()
    assert declared.isdisjoint({'monitoring.operation_logs', 'pipeline.configure_local_agent'})


@pytest.mark.asyncio
async def test_knowledge_document_mcp_tools_preserve_versioned_edit_contract(monkeypatch):
    server = LangBotMCPServer(_app())
    context = SimpleNamespace(workspace_uuid='workspace')
    monkeypatch.setattr(mcp_server, 'get_request_context', lambda: context)
    monkeypatch.setattr(mcp_server.usage, 'inc', lambda *args, **kwargs: None)
    tools = {item.name: item for item in await server.mcp.list_tools()}
    assert {
        'list_knowledge_files',
        'get_knowledge_document',
        'create_knowledge_document',
        'edit_knowledge_document',
        'list_knowledge_document_versions',
        'get_knowledge_document_version',
    } <= tools.keys()
    declared = {item.operation_id for item in MCP_EXPOSURES}
    assert declared.isdisjoint({'knowledge.document.save', 'knowledge.document.restore'})
    change = {'kb_uuid': 'kb-a', 'file_id': 'doc-a', 'expected_version': 2, 'old_text': '旧条款', 'new_text': '新条款'}
    schema = tools['edit_knowledge_document'].inputSchema
    assert set(schema['required']) == set(change)
    assert schema['properties']['expected_version']['minimum'] == 1
    execute = AsyncMock(return_value={'file_id': 'doc-a', 'version': 3})
    monkeypatch.setattr(server.application_api, 'execute', execute)
    for invalid in (True, '1', 0, 1.0, None):
        with pytest.raises(ToolError, match='expected_version'):
            await server.mcp.call_tool('edit_knowledge_document', {**change, 'expected_version': invalid})
    execute.assert_not_awaited()
    await server.mcp.call_tool('edit_knowledge_document', change)
    execute.assert_awaited_once_with('knowledge.document.edit', context, change)


@pytest.mark.asyncio
async def test_create_artifact_is_the_only_base64_adapter(monkeypatch):
    app = _app()
    server = LangBotMCPServer(app)
    monkeypatch.setattr(mcp_server.usage, 'inc', lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_server, 'get_request_context', lambda: SimpleNamespace(workspace_uuid='workspace'))
    calls = []

    async def execute(operation_id, payload):
        calls.append((operation_id, payload))
        return {'id': 'artifact-1'}

    monkeypatch.setattr(server, 'execute_operation', execute)
    await server.mcp.call_tool(
        'create_artifact',
        {'filename': 'hello.txt', 'content_base64': base64.b64encode(b'hello').decode()},
    )
    assert calls == [
        (
            'artifact.create',
            {
                'filename': 'hello.txt',
                'mime_type': 'application/octet-stream',
                'ttl_seconds': 86400,
                'content': b'hello',
            },
        )
    ]


@pytest.mark.asyncio
async def test_saved_workflows_come_back_without_secrets():
    workflow = {
        'uuid': 'w',
        'graph': {
            'nodes': [{'id': 's', 'type': 'start', 'config': {'type': 'webhook', 'secret': 's3cret'}}],
            'edges': [],
        },
    }
    service = SimpleNamespace(
        get_workflow=AsyncMock(return_value=workflow),
        create_workflow=AsyncMock(return_value='w'),
        update_workflow=AsyncMock(),
        workflow_response=AsyncMock(side_effect=lambda *_: {'workflow': copy.deepcopy(workflow), 'issues': []}),
    )
    api = ApplicationAPI(SimpleNamespace(**vars(_app()), workflow_service=service))
    for operation, payload in (
        ('workflow.create', {'workflow_data': {}}),
        ('workflow.update', {'workflow_uuid': 'w', 'workflow_data': {}}),
    ):
        spec = api.operation(operation)
        saved = await spec.handler(api.ap, SimpleNamespace(), spec.input_type.model_validate(payload))
        assert saved['workflow']['uuid'] == 'w' and 's3cret' not in json.dumps(saved)
