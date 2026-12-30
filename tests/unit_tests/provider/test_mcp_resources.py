from __future__ import annotations

import asyncio
import base64
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from mcp import types as mcp_types
from mcp.shared.exceptions import McpError

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.pipeline.pool import ExecutionContextMismatchError
from langbot.pkg.provider.tools.errors import ToolExecutionDeniedError
from langbot.pkg.provider.tools.loaders.mcp import (
    MCP_RESOURCE_CONTEXT_QUERY_KEY,
    MCP_RESOURCE_TRACE_QUERY_KEY,
    MCP_TOOL_CALL_TIMEOUT_DEFAULT_SECONDS,
    MCP_TOOL_PDF_MAX_BYTES,
    MCP_TOOL_LIST_RESOURCES,
    MCP_TOOL_READ_RESOURCE,
    MCPLoader,
    MCPSessionStatus,
    MCPToolCallTimeoutError,
    RuntimeMCPSession,
)
from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError


TEST_EXECUTION_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
    query_uuid='query-a',
)


def _app() -> SimpleNamespace:
    return SimpleNamespace(
        logger=Mock(),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(
                return_value=SimpleNamespace(
                    instance_uuid='instance-a',
                    workspace_uuid='workspace-a',
                    placement_generation=1,
                )
            )
        ),
    )


def _connected_session(
    *,
    name: str = 'docs',
    uuid: str = 'srv-1',
    resources: list[dict] | None = None,
    templates: list[dict] | None = None,
    execution_context: ExecutionContext = TEST_EXECUTION_CONTEXT,
) -> RuntimeMCPSession:
    session = RuntimeMCPSession(
        name,
        {'uuid': uuid, 'mode': 'remote'},
        True,
        _app(),
        execution_context,
    )
    session.status = MCPSessionStatus.CONNECTED
    session.session = SimpleNamespace(read_resource=AsyncMock())
    session.resources = resources or [
        {
            'uri': 'file:///README.md',
            'name': 'README.md',
            'title': '',
            'description': '',
            'mime_type': 'text/markdown',
            'size': None,
            'icons': [],
            'annotations': {},
            '_meta': {},
        }
    ]
    session.resource_templates = templates or []
    return session


@pytest.mark.asyncio
async def test_explicit_tool_pdf_resource_remains_structured_for_model_consumption():
    session = _connected_session()
    pdf = b'%PDF-1.7 explicit tool result'
    session.session.call_tool = AsyncMock(
        return_value=mcp_types.CallToolResult(
            content=[
                mcp_types.EmbeddedResource(
                    type='resource',
                    resource=mcp_types.BlobResourceContents(
                        uri='langbot-artifact:///sample%20report.pdf',
                        mimeType='application/pdf',
                        blob=base64.b64encode(pdf).decode(),
                    ),
                ),
            ]
        )
    )
    result = await session.invoke_mcp_tool('read_artifact_content', {'artifact_id': 'art_current', 'mode': 'native'})
    assert len(result) == 1 and result[0].type == 'file_base64'
    assert result[0].file_name == 'sample report.pdf'
    assert result[0].file_base64 == 'data:application/pdf;base64,' + base64.b64encode(pdf).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'blob,error',
    [
        ('not valid base64', 'invalid PDF base64'),
        ('x' * (4 * ((MCP_TOOL_PDF_MAX_BYTES + 2) // 3) + 1), 'read size limit'),
        (base64.b64encode(b'x' * (MCP_TOOL_PDF_MAX_BYTES + 1)).decode(), 'read size limit'),
    ],
)
async def test_explicit_tool_pdf_resource_rejects_invalid_or_oversized_payload(blob, error):
    session = _connected_session()
    resource = mcp_types.BlobResourceContents.model_construct(
        uri='langbot-artifact:///invalid.pdf',
        mimeType='application/pdf',
        blob=blob,
    )
    block = mcp_types.EmbeddedResource.model_construct(type='resource', resource=resource)
    with pytest.raises(ValueError, match=error):
        session._content_to_provider_elements(block, source_tool='read_artifact_content')


def test_non_pdf_tool_resource_keeps_binary_omitted_behavior():
    session = _connected_session()
    result = session._content_to_provider_elements(
        mcp_types.EmbeddedResource(
            type='resource',
            resource=mcp_types.BlobResourceContents(
                uri='langbot-artifact:///archive.zip',
                mimeType='application/zip',
                blob='aGk=',
            ),
        ),
        source_tool='download_archive',
    )
    assert len(result) == 1 and '"binary_omitted": true' in result[0].text


def _query(variables: dict | None = None, context: ExecutionContext = TEST_EXECUTION_CONTEXT) -> SimpleNamespace:
    return SimpleNamespace(
        instance_uuid=context.instance_uuid,
        workspace_uuid=context.workspace_uuid,
        placement_generation=context.placement_generation,
        bot_uuid=context.bot_uuid,
        pipeline_uuid=context.pipeline_uuid,
        query_uuid=context.query_uuid,
        variables=variables or {},
    )


def _register_session(loader: MCPLoader, session: RuntimeMCPSession) -> None:
    loader._register_session(
        session.execution_context,
        session.server_name,
        session,
    )


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request('POST', 'https://example.com/mcp')
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(f'HTTP {status_code}', request=request, response=response)


def _tool_result(text: str = 'ok') -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type='text', text=text)],
        isError=False,
    )


@pytest.mark.asyncio
async def test_refresh_lists_tools_from_every_page():
    session = _connected_session()

    def page(names, next_cursor):
        tools = [mcp_types.Tool(name=name, inputSchema={'type': 'object'}) for name in names]
        return mcp_types.ListToolsResult(tools=tools, nextCursor=next_cursor)

    list_tools = AsyncMock(side_effect=[page(['first', 'second'], 'page-2'), page(['third'], None)])
    session.session = SimpleNamespace(
        get_server_capabilities=Mock(return_value=None),
        list_tools=list_tools,
        list_resources=AsyncMock(return_value=mcp_types.ListResourcesResult(resources=[])),
        list_resource_templates=AsyncMock(return_value=mcp_types.ListResourceTemplatesResult(resourceTemplates=[])),
    )

    await session.refresh()

    assert [function.name for function in session.functions] == ['first', 'second', 'third']
    assert [c.args for c in list_tools.await_args_list] == [(None,), ('page-2',)]


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [{'city': '西安', 'items': [0, False, None]}, {}])
async def test_mcp_tool_returns_structured_only_result_as_json_text(payload):
    session = _connected_session()
    session.session.call_tool = AsyncMock(return_value=mcp_types.CallToolResult(content=[], structuredContent=payload))

    result = await session.invoke_mcp_tool('lookup', {})

    assert len(result) == 1 and result[0].type == 'text'
    assert json.loads(result[0].text) == payload


@pytest.mark.asyncio
async def test_mcp_tool_keeps_content_blocks_without_appending_structured_result():
    session = _connected_session()
    session.session.call_tool = AsyncMock(
        return_value=mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(type='text', text='summary'),
                mcp_types.ImageContent(type='image', data='aGk=', mimeType='image/png'),
            ],
            structuredContent={'value': 42},
        )
    )

    result = await session.invoke_mcp_tool('lookup', {})

    assert [item.type for item in result] == ['text', 'image_base64']
    assert result[0].text == 'summary'
    assert result[1].image_base64 == 'aGk='


@pytest.mark.asyncio
async def test_mcp_tool_distinguishes_empty_success_from_structured_error():
    session = _connected_session()
    session.session.call_tool = AsyncMock(
        side_effect=[
            mcp_types.CallToolResult(content=[]),
            mcp_types.CallToolResult(content=[], structuredContent={'value': 42}, isError=True),
        ]
    )

    assert await session.invoke_mcp_tool('lookup', {}) == []
    with pytest.raises(Exception, match='Unknown error from MCP tool'):
        await session.invoke_mcp_tool('lookup', {})


@pytest.mark.asyncio
async def test_invoke_mcp_tool_uses_configurable_request_timeout():
    session = RuntimeMCPSession(
        'slow-tools',
        {
            'uuid': 'srv-1',
            'mode': 'remote',
            'tool_call_timeout_sec': 900,
        },
        True,
        _app(),
        TEST_EXECUTION_CONTEXT,
    )
    session.session = SimpleNamespace(call_tool=AsyncMock(return_value=_tool_result()))

    result = await session.invoke_mcp_tool('render_video', {'quality': 'high'})

    assert result[0].text == 'ok'
    session.session.call_tool.assert_awaited_once_with(
        'render_video',
        {'quality': 'high'},
        read_timeout_seconds=timedelta(seconds=900),
    )


@pytest.mark.asyncio
async def test_invoke_mcp_tool_zero_timeout_disables_request_deadline():
    session = RuntimeMCPSession(
        'unbounded-tools',
        {
            'uuid': 'srv-1',
            'mode': 'remote',
            'tool_call_timeout_sec': 0,
        },
        True,
        _app(),
        TEST_EXECUTION_CONTEXT,
    )
    session.session = SimpleNamespace(call_tool=AsyncMock(return_value=_tool_result()))

    await session.invoke_mcp_tool('long_job', {})

    session.session.call_tool.assert_awaited_once_with(
        'long_job',
        {},
        read_timeout_seconds=None,
    )


@pytest.mark.asyncio
async def test_invoke_mcp_tool_timeout_is_not_retried_and_session_remains_usable():
    session = RuntimeMCPSession(
        'recoverable-tools',
        {
            'uuid': 'srv-1',
            'mode': 'remote',
            'tool_call_timeout_sec': 5,
        },
        True,
        _app(),
        TEST_EXECUTION_CONTEXT,
    )
    timeout = McpError(
        mcp_types.ErrorData(
            code=httpx.codes.REQUEST_TIMEOUT,
            message='Timed out while waiting for response to ClientRequest. Waited 5 seconds.',
        )
    )
    call_tool = AsyncMock(side_effect=[timeout, _tool_result('recovered')])
    session.session = SimpleNamespace(call_tool=call_tool)

    with pytest.raises(
        MCPToolCallTimeoutError,
        match="MCP tool 'long_job' on server 'recoverable-tools' timed out after 5 seconds",
    ):
        await session.invoke_mcp_tool('long_job', {})

    assert call_tool.await_count == 1
    second_result = await session.invoke_mcp_tool('health_check', {})
    assert second_result[0].text == 'recovered'
    assert call_tool.await_count == 2


@pytest.mark.parametrize('invalid_timeout', [-1, float('inf'), 1e300, True, 'not-a-number'])
def test_invalid_tool_call_timeout_falls_back_to_default(invalid_timeout):
    ap = _app()
    session = RuntimeMCPSession(
        'invalid-timeout',
        {
            'uuid': 'srv-1',
            'mode': 'remote',
            'tool_call_timeout_sec': invalid_timeout,
        },
        True,
        ap,
        TEST_EXECUTION_CONTEXT,
    )

    assert session.tool_call_timeout_sec == MCP_TOOL_CALL_TIMEOUT_DEFAULT_SECONDS
    ap.logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_remote_transport_falls_back_to_sse_for_compatible_http_status_in_exception_group():
    session = RuntimeMCPSession(
        'remote',
        {'uuid': 'srv-1', 'mode': 'remote', 'url': 'https://example.com/mcp'},
        True,
        _app(),
        TEST_EXECUTION_CONTEXT,
    )
    session._init_streamable_http_server = AsyncMock(
        side_effect=ExceptionGroup('transport failed', [_http_status_error(405)])
    )
    session._init_sse_server = AsyncMock()

    await session._init_remote_server()

    session._init_streamable_http_server.assert_awaited_once()
    session._init_sse_server.assert_awaited_once()


@pytest.mark.asyncio
async def test_remote_transport_does_not_fallback_for_auth_http_status():
    session = RuntimeMCPSession(
        'remote',
        {'uuid': 'srv-1', 'mode': 'remote', 'url': 'https://example.com/mcp'},
        True,
        _app(),
        TEST_EXECUTION_CONTEXT,
    )
    error = _http_status_error(403)
    session._init_streamable_http_server = AsyncMock(side_effect=error)
    session._init_sse_server = AsyncMock()

    with pytest.raises(httpx.HTTPStatusError):
        await session._init_remote_server()

    session._init_streamable_http_server.assert_awaited_once()
    session._init_sse_server.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_resource_envelope_truncates_caches_and_records_trace():
    session = _connected_session()
    session.session.read_resource.return_value = mcp_types.ReadResourceResult(
        contents=[
            mcp_types.TextResourceContents(
                uri='file:///README.md',
                mimeType='text/markdown',
                text='abcdef',
            )
        ]
    )
    query = _query()

    first = await session.read_resource_envelope(
        'file:///README.md',
        max_bytes=4,
        source='ui_preview',
        query=query,
    )
    second = await session.read_resource_envelope(
        'file:///README.md',
        max_bytes=4,
        source='agent_tool',
        query=query,
    )

    assert first['contents'][0]['text'] == 'abcd'
    assert first['contents'][0]['bytes'] == 6
    assert first['truncated'] is True
    assert first['cache_hit'] is False
    assert second['cache_hit'] is True
    assert second['source'] == 'agent_tool'
    assert session.session.read_resource.await_count == 1

    traces = query.variables[MCP_RESOURCE_TRACE_QUERY_KEY]
    assert [trace['source'] for trace in traces] == ['ui_preview', 'agent_tool']
    assert traces[1]['cache_hit'] is True


@pytest.mark.asyncio
async def test_read_resource_envelope_shares_byte_budget_across_text_contents():
    session = _connected_session()
    session.session.read_resource.return_value = mcp_types.ReadResourceResult(
        contents=[
            mcp_types.TextResourceContents(
                uri='file:///README.md#first',
                mimeType='text/plain',
                text='abc',
            ),
            mcp_types.TextResourceContents(
                uri='file:///README.md#second',
                mimeType='text/plain',
                text='def',
            ),
        ]
    )

    envelope = await session.read_resource_envelope('file:///README.md', max_bytes=4)

    assert [item['text'] for item in envelope['contents']] == ['abc', 'd']
    assert envelope['contents'][0]['truncated'] is False
    assert envelope['contents'][1]['truncated'] is True
    assert envelope['bytes'] == 6
    assert envelope['truncated'] is True


@pytest.mark.asyncio
async def test_read_resource_envelope_omits_binary_by_default():
    session = _connected_session(
        resources=[
            {
                'uri': 'file:///image.png',
                'name': 'image.png',
                'title': '',
                'description': '',
                'mime_type': 'image/png',
                'size': 4,
                'icons': [],
                'annotations': {},
                '_meta': {},
            }
        ]
    )
    session.session.read_resource.return_value = mcp_types.ReadResourceResult(
        contents=[
            mcp_types.BlobResourceContents(
                uri='file:///image.png',
                mimeType='image/png',
                blob=base64.b64encode(b'\x00\x01\x02\x03').decode(),
            )
        ]
    )

    envelope = await session.read_resource_envelope('file:///image.png')

    content = envelope['contents'][0]
    assert content['type'] == 'blob'
    assert content['blob'] is None
    assert content['bytes'] == 4
    assert content['binary_omitted'] is True
    assert envelope['truncated'] is True
    assert envelope['warnings'] == ['Binary resource content omitted from response.']


@pytest.mark.asyncio
async def test_read_resource_envelope_rejects_unlisted_uri():
    session = _connected_session()

    with pytest.raises(ValueError, match='Resource URI is not available'):
        await session.read_resource_envelope('file:///secret.txt')

    session.session.read_resource.assert_not_called()


def test_resource_uri_allowed_supports_listed_templates_conservatively():
    session = _connected_session(
        resources=[],
        templates=[
            {
                'uri_template': 'repo://{owner}/{repo}/file/{path}',
                'name': 'repository file',
                'title': '',
                'description': '',
                'mime_type': 'text/plain',
                'icons': [],
                'annotations': {},
                '_meta': {},
            }
        ],
    )

    assert session.resource_uri_allowed('repo://langbot-app/LangBot/file/src/main.py') is True
    assert session.resource_uri_allowed('repo://langbot-app/LangBot/issues/1') is False
    assert session.resource_uri_allowed('https://example.com/secret') is False


@pytest.mark.asyncio
async def test_mcp_loader_can_hide_synthetic_resource_tools():
    loader = MCPLoader(_app())
    session = _connected_session()
    _register_session(loader, session)

    with_resource_tools = await loader.get_tools(
        TEST_EXECUTION_CONTEXT,
        ['srv-1'],
        include_resource_tools=True,
    )
    without_resource_tools = await loader.get_tools(
        TEST_EXECUTION_CONTEXT,
        ['srv-1'],
        include_resource_tools=False,
    )

    assert {tool.name for tool in with_resource_tools} == {
        MCP_TOOL_LIST_RESOURCES,
        MCP_TOOL_READ_RESOURCE,
    }
    assert without_resource_tools == []


@pytest.mark.asyncio
async def test_mcp_loader_refuses_resource_tool_calls_when_agent_read_disabled():
    loader = MCPLoader(_app())
    session = _connected_session()
    _register_session(loader, session)
    query = _query(
        {
            '_pipeline_bound_mcp_servers': ['srv-1'],
            '_pipeline_mcp_resource_agent_read_enabled': False,
        }
    )

    with pytest.raises(ToolExecutionDeniedError, match='MCP resource agent reads are disabled'):
        await loader.invoke_tool(
            MCP_TOOL_READ_RESOURCE,
            {'server_name': 'docs', 'uri': 'file:///README.md'},
            query,
        )

    session.session.read_resource.assert_not_called()


@pytest.mark.asyncio
async def test_empty_mcp_context_still_validates_identity_and_live_sessions():
    app = _app()
    loader = MCPLoader(app)
    query = _query()
    query._execution_context = TEST_EXECUTION_CONTEXT
    query.query_uuid = 'wrong-query'
    with pytest.raises(ExecutionContextMismatchError):
        await loader.build_resource_context_for_query(query)

    query.query_uuid = TEST_EXECUTION_CONTEXT.query_uuid
    assert await loader.build_resource_context_for_query(query) == ''
    app.workspace_service.get_execution_binding.assert_not_awaited()
    _register_session(loader, _connected_session())
    app.workspace_service.get_execution_binding.side_effect = WorkspaceGenerationMismatchError('stale')
    with pytest.raises(WorkspaceGenerationMismatchError):
        await loader.build_resource_context_for_query(query)


@pytest.mark.asyncio
async def test_build_resource_context_for_query_uses_only_bound_attached_text_resources():
    loader = MCPLoader(_app())
    docs = _connected_session(name='docs', uuid='srv-1')
    docs.session.read_resource.return_value = mcp_types.ReadResourceResult(
        contents=[
            mcp_types.TextResourceContents(
                uri='file:///README.md',
                mimeType='text/markdown',
                text='LangBot MCP resource context',
            )
        ]
    )
    other = _connected_session(name='other', uuid='srv-2')
    other.session.read_resource.return_value = mcp_types.ReadResourceResult(
        contents=[
            mcp_types.TextResourceContents(
                uri='file:///README.md',
                mimeType='text/markdown',
                text='must not be injected',
            )
        ]
    )
    _register_session(loader, docs)
    _register_session(loader, other)
    query = _query(
        {
            '_pipeline_bound_mcp_servers': ['srv-1'],
            '_pipeline_mcp_resource_attachments': [
                {'server_uuid': 'srv-1', 'server_name': 'docs', 'uri': 'file:///README.md', 'mode': 'pinned'},
                {'server_uuid': 'srv-2', 'server_name': 'other', 'uri': 'file:///README.md', 'mode': 'pinned'},
            ],
        }
    )

    context = await loader.build_resource_context_for_query(query)

    assert '<mcp_resource ' in context
    assert 'server="docs"' in context
    assert 'LangBot MCP resource context' in context
    assert 'must not be injected' not in context
    assert query.variables[MCP_RESOURCE_CONTEXT_QUERY_KEY]['resource_count'] == 1
    docs.session.read_resource.assert_awaited_once()
    other.session.read_resource.assert_not_called()


def test_mcp_loader_session_keys_do_not_collide_between_workspaces():
    loader = MCPLoader(_app())
    workspace_b = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-b',
        placement_generation=1,
        query_uuid='query-b',
    )
    session_a = _connected_session(name='docs', uuid='srv-a')
    session_b = _connected_session(
        name='docs',
        uuid='srv-b',
        execution_context=workspace_b,
    )
    _register_session(loader, session_a)
    _register_session(loader, session_b)

    assert len(loader.sessions) == 2
    assert loader.get_session(TEST_EXECUTION_CONTEXT, 'docs') is session_a
    assert loader.get_session(workspace_b, 'docs') is session_b
    assert loader.get_session(TEST_EXECUTION_CONTEXT, 'docs') is not loader.get_session(workspace_b, 'docs')


@pytest.mark.asyncio
async def test_mcp_tool_result_is_discarded_when_generation_changes_during_call():
    session = _connected_session()
    binding = SimpleNamespace(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    session.ap.workspace_service.get_execution_binding.side_effect = [
        binding,
        binding,
        WorkspaceGenerationMismatchError('generation changed during tool call'),
    ]
    session.session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, content=[])))

    with pytest.raises(WorkspaceGenerationMismatchError):
        await session.invoke_mcp_tool('side_effecting_tool', {})

    session.session.call_tool.assert_awaited_once_with(
        'side_effecting_tool',
        {},
        read_timeout_seconds=timedelta(seconds=MCP_TOOL_CALL_TIMEOUT_DEFAULT_SECONDS),
    )


@pytest.mark.asyncio
async def test_mcp_resource_cache_is_not_served_to_stale_generation():
    session = _connected_session()
    session._resource_cache[('file:///README.md', 10, None, False)] = {
        'cached_at': 0,
        'envelope': {'contents': [{'type': 'text', 'text': 'stale'}]},
    }
    session.ap.workspace_service.get_execution_binding.side_effect = WorkspaceGenerationMismatchError(
        'stale generation'
    )

    with pytest.raises(WorkspaceGenerationMismatchError):
        await session.read_resource_envelope('file:///README.md', max_bytes=10)

    session.session.read_resource.assert_not_awaited()


@pytest.mark.asyncio
async def test_directory_projection_retires_idle_mcp_scope_without_db_poll():
    loader = MCPLoader(_app())

    # Keep the timed path focused on scope retirement rather than Mock
    # allocation and garbage collection across 100 simulated Workspaces.
    class Session:
        def __init__(self, server_name):
            self.server_name = server_name
            self.shutdown_calls = 0

        async def shutdown(self):
            self.shutdown_calls += 1

    sessions = []
    for index in range(100):
        context = ExecutionContext(
            instance_uuid='instance-a',
            workspace_uuid=f'workspace-{index}',
            placement_generation=1,
        )
        session = Session(f'server-{index}')
        loader._register_session(context, session.server_name, session)
        sessions.append(session)

    loader.reconcile_execution_projection('instance-a', {})
    reconcile_task = loader._projection_reconcile_task
    assert reconcile_task is not None
    assert len(loader._pending_projection_retirements) == 100

    # A second projection coalesces into the same worker instead of creating
    # one timer or task per Workspace.
    loader.reconcile_execution_projection('instance-a', {})
    assert loader._projection_reconcile_task is reconcile_task

    await asyncio.wait_for(reconcile_task, timeout=1)

    assert loader.sessions == {}
    assert loader._scope_generations == {}
    assert loader._pending_projection_retirements == set()
    assert all(session.shutdown_calls == 1 for session in sessions)
    loader.ap.workspace_service.get_execution_binding.assert_not_awaited()


@pytest.mark.asyncio
async def test_directory_projection_keeps_matching_and_unaffected_mcp_scopes():
    loader = MCPLoader(_app())
    matching = _connected_session()
    other_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-b',
        placement_generation=1,
    )
    unaffected = _connected_session(
        name='other',
        uuid='srv-2',
        execution_context=other_context,
    )
    _register_session(loader, matching)
    _register_session(loader, unaffected)

    loader.reconcile_execution_projection(
        'instance-a',
        {'workspace-a': 1},
        affected_workspace_uuids={'workspace-a'},
    )
    await asyncio.sleep(0)

    assert loader.get_session(TEST_EXECUTION_CONTEXT, 'docs') is matching
    assert loader.get_session(other_context, 'other') is unaffected
    assert loader._projection_reconcile_task is None


@pytest.mark.asyncio
async def test_mcp_loader_shutdown_cancels_startup_tasks_and_closes_sessions_concurrently():
    loader = MCPLoader(_app())
    hosted_cancelled = asyncio.Event()

    async def pending_host():
        try:
            await asyncio.Event().wait()
        finally:
            hosted_cancelled.set()

    hosted_task = asyncio.create_task(pending_host())
    await asyncio.sleep(0)
    loader._hosted_mcp_tasks = [hosted_task]

    started: set[str] = set()
    all_started = asyncio.Event()

    class Session:
        def __init__(self, name: str):
            self.name = name
            self.server_name = name

        async def shutdown(self):
            started.add(self.name)
            if len(started) == 2:
                all_started.set()
            await all_started.wait()

    loader.sessions = {'one': Session('one'), 'two': Session('two')}

    await asyncio.wait_for(loader.shutdown(), timeout=1)

    assert hosted_cancelled.is_set()
    assert hosted_task.cancelled()
    assert started == {'one', 'two'}
    assert loader._hosted_mcp_tasks == []
    assert loader.sessions == {}


@pytest.mark.asyncio
async def test_completed_mcp_host_tasks_do_not_accumulate():
    loader = MCPLoader(_app())
    task = asyncio.create_task(asyncio.sleep(0))

    loader.track_hosted_task(task, TEST_EXECUTION_CONTEXT)
    await task
    await asyncio.sleep(0)

    assert loader._hosted_mcp_tasks == []
    assert loader._hosted_mcp_tasks_by_scope == {}
    assert loader._scope_generations == {}


@pytest.mark.asyncio
async def test_generation_advance_cancels_host_tasks_and_closes_old_sessions():
    loader = MCPLoader(_app())
    old_session = SimpleNamespace(
        server_name='old',
        shutdown=AsyncMock(),
    )
    loader._register_session(
        TEST_EXECUTION_CONTEXT,
        old_session.server_name,
        old_session,
    )

    async def pending_host():
        await asyncio.Event().wait()

    hosted_task = asyncio.create_task(pending_host())
    loader.track_hosted_task(hosted_task, TEST_EXECUTION_CONTEXT)
    await asyncio.sleep(0)
    next_context = ExecutionContext(
        instance_uuid=TEST_EXECUTION_CONTEXT.instance_uuid,
        workspace_uuid=TEST_EXECUTION_CONTEXT.workspace_uuid,
        placement_generation=2,
    )
    loader.ap.workspace_service.get_execution_binding = AsyncMock(
        return_value=SimpleNamespace(
            instance_uuid=next_context.instance_uuid,
            workspace_uuid=next_context.workspace_uuid,
            placement_generation=next_context.placement_generation,
        )
    )

    await loader._assert_execution_active(next_context)

    assert hosted_task.cancelled()
    old_session.shutdown.assert_awaited_once_with()
    assert loader.sessions == {}
    assert loader._session_keys_by_scope == {}
    assert loader._hosted_mcp_tasks_by_scope == {}
    assert loader._scope_generations == {}


def test_session_lookup_uses_scope_index_without_global_iteration():
    class NoGlobalIterationDict(dict):
        def __iter__(self):
            raise AssertionError('MCP lookup scanned every tenant session')

        def items(self):
            raise AssertionError('MCP lookup scanned every tenant session')

        def values(self):
            raise AssertionError('MCP lookup scanned every tenant session')

    loader = MCPLoader(_app())
    target_context = None
    target_session = None
    for index in range(1_000):
        context = ExecutionContext(
            instance_uuid='instance-a',
            workspace_uuid=f'workspace-{index}',
            placement_generation=1,
        )
        session = SimpleNamespace(server_name=f'server-{index}')
        loader._register_session(context, session.server_name, session)
        if index == 777:
            target_context = context
            target_session = session
    loader._sessions = NoGlobalIterationDict(loader._sessions)

    assert loader._sessions_for_context(target_context) == [target_session]


@pytest.mark.asyncio
async def test_mcp_startup_concurrency_is_instance_bounded():
    app = _app()
    app.instance_config = SimpleNamespace(data={'mcp': {'lifecycle_concurrency': 2}})
    loader = MCPLoader(app)
    active = 0
    maximum_active = 0
    release = asyncio.Event()

    async def fake_host(_context, _config):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        if maximum_active == 2:
            release.set()
        await release.wait()
        await asyncio.sleep(0)
        active -= 1

    loader._host_mcp_server = fake_host

    await asyncio.gather(
        *(
            loader.host_mcp_server(
                TEST_EXECUTION_CONTEXT,
                {'name': f'server-{index}'},
            )
            for index in range(20)
        )
    )

    assert loader._lifecycle_concurrency == 2
    assert maximum_active == 2


@pytest.mark.asyncio
async def test_mcp_startup_dispatcher_does_not_create_every_server_task_at_once():
    app = _app()
    app.instance_config = SimpleNamespace(data={'mcp': {'lifecycle_concurrency': 2}})
    loader = MCPLoader(app)
    started = 0
    first_batch_started = asyncio.Event()
    release = asyncio.Event()

    async def fake_host(_context, _config):
        nonlocal started
        started += 1
        if started == 2:
            first_batch_started.set()
        await release.wait()

    loader.host_mcp_server = fake_host
    configs = [(TEST_EXECUTION_CONTEXT, {'name': f'server-{index}'}) for index in range(20)]

    dispatch_task = asyncio.create_task(loader._host_server_configs_bounded(configs))
    await asyncio.wait_for(first_batch_started.wait(), timeout=1)

    assert started == 2
    assert len(loader._hosted_mcp_tasks) == 2

    release.set()
    await dispatch_task
    await asyncio.sleep(0)

    assert started == 20
    assert loader._hosted_mcp_tasks == []
    assert loader._hosted_mcp_tasks_by_scope == {}


def test_invalid_mcp_lifecycle_concurrency_uses_safe_default():
    app = _app()
    app.instance_config = SimpleNamespace(data={'mcp': {'lifecycle_concurrency': True}})

    assert MCPLoader(app)._lifecycle_concurrency == 16
