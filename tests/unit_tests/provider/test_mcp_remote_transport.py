from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp import web
from mcp import types as mcp_types

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.provider.tools.loaders.mcp import (
    MCPConnectionLostError,
    MCPSessionStatus,
    MCPToolCallTimeoutError,
    RuntimeMCPSession,
)
from langbot.pkg.provider.tools.loaders.mcp_stdio import MCPSessionErrorPhase


TEST_EXECUTION_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


TEST_EXECUTION_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


@pytest.fixture(autouse=True)
def _isolate_loopback_transport_from_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real loopback transport tests independent of workstation proxies."""
    for variable in (
        'ALL_PROXY',
        'all_proxy',
        'HTTP_PROXY',
        'http_proxy',
        'HTTPS_PROXY',
        'https_proxy',
    ):
        monkeypatch.delenv(variable, raising=False)


class _TransportProbe:
    def __init__(self, streamable_status: int | None, streamable_headers: dict[str, str] | None = None) -> None:
        self.streamable_status = streamable_status
        self.streamable_headers = streamable_headers or {}
        self.streamable_posts = 0
        self.streamable_messages: list[str] = []
        self.sse_gets = 0
        self.sse_messages: list[str] = []
        self.streamable_request_started = asyncio.Event()
        self.release_streamable_request = asyncio.Event()
        self._sse_response: web.StreamResponse | None = None

    async def handle_mcp_endpoint(self, request: web.Request) -> web.StreamResponse:
        if request.method == 'POST':
            self.streamable_posts += 1
            self.streamable_request_started.set()
            if self.streamable_status is None:
                await self.release_streamable_request.wait()
                return web.Response(status=204)
            if self.streamable_status == 200:
                message = await request.json()
                method = message.get('method', '')
                self.streamable_messages.append(method)
                if method == 'initialize':
                    return web.json_response(
                        {
                            'jsonrpc': '2.0',
                            'id': message['id'],
                            'result': {
                                'protocolVersion': mcp_types.LATEST_PROTOCOL_VERSION,
                                'capabilities': {'tools': {}},
                                'serverInfo': {'name': 'streamable-test', 'version': '1.0.0'},
                            },
                        }
                    )
                if method == 'tools/list':
                    return web.json_response(
                        {
                            'jsonrpc': '2.0',
                            'id': message['id'],
                            'result': {
                                'tools': [
                                    {
                                        'name': 'echo',
                                        'description': 'Echo test input',
                                        'inputSchema': {'type': 'object'},
                                    }
                                ]
                            },
                        }
                    )
                if method in ('resources/list', 'resources/templates/list'):
                    key = 'resourceTemplates' if method == 'resources/templates/list' else 'resources'
                    return web.json_response({'jsonrpc': '2.0', 'id': message['id'], 'result': {key: []}})
                if method == 'tools/call':
                    tool_name = message.get('params', {}).get('name')
                    if tool_name == 'hang':
                        return web.Response(status=202)
                    if tool_name == 'drop':
                        # Same client-side outcome as a DNS/connect failure on
                        # the tool-call POST: the HTTP request itself errors.
                        assert request.transport is not None
                        request.transport.abort()
                        raise asyncio.CancelledError
                    return web.json_response(
                        {
                            'jsonrpc': '2.0',
                            'id': message['id'],
                            'result': {
                                'content': [
                                    {
                                        'type': 'text',
                                        'text': 'healthy',
                                    }
                                ],
                                'isError': False,
                            },
                        }
                    )
                return web.Response(status=202)
            return web.Response(status=self.streamable_status, headers=self.streamable_headers)

        self.sse_gets += 1
        response = web.StreamResponse(
            status=200,
            headers={
                'Content-Type': 'text/event-stream',
                'Cache-Control': 'no-cache',
            },
        )
        await response.prepare(request)
        self._sse_response = response
        await response.write(b'event: endpoint\ndata: /messages?session_id=test-session\n\n')
        try:
            while request.transport is not None and not request.transport.is_closing():
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise
        return response

    async def handle_sse_message(self, request: web.Request) -> web.Response:
        message = await request.json()
        method = message.get('method', '')
        self.sse_messages.append(method)

        if method == 'initialize':
            response_message = {
                'jsonrpc': '2.0',
                'id': message['id'],
                'result': {
                    'protocolVersion': mcp_types.LATEST_PROTOCOL_VERSION,
                    'capabilities': {},
                    'serverInfo': {'name': 'legacy-sse-test', 'version': '1.0.0'},
                },
            }
            assert self._sse_response is not None
            payload = json.dumps(response_message, separators=(',', ':'))
            await self._sse_response.write(f'event: message\ndata: {payload}\n\n'.encode())

        return web.Response(status=202)


@asynccontextmanager
async def _transport_server(streamable_status: int | None, streamable_headers: dict[str, str] | None = None):
    probe = _TransportProbe(streamable_status, streamable_headers)
    application = web.Application()
    application.router.add_route('*', '/mcp', probe.handle_mcp_endpoint)
    application.router.add_post('/messages', probe.handle_sse_message)
    runner = web.AppRunner(application, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    server = cast(asyncio.Server, site._server)
    port = server.sockets[0].getsockname()[1]
    try:
        yield probe, f'http://127.0.0.1:{port}/mcp'
    finally:
        await runner.cleanup()


def _session(
    url: str,
    *,
    timeout: float = 2,
    tool_call_timeout_sec: float = 300,
) -> RuntimeMCPSession:
    app = cast(
        Any,
        SimpleNamespace(
            logger=Mock(),
            workspace_service=SimpleNamespace(
                get_execution_binding=AsyncMock(
                    return_value=SimpleNamespace(
                        instance_uuid=TEST_EXECUTION_CONTEXT.instance_uuid,
                        workspace_uuid=TEST_EXECUTION_CONTEXT.workspace_uuid,
                        placement_generation=TEST_EXECUTION_CONTEXT.placement_generation,
                    )
                )
            ),
        ),
    )
    return RuntimeMCPSession(
        'remote-transport-test',
        {
            'uuid': 'srv-1',
            'mode': 'remote',
            'url': url,
            'timeout': timeout,
            'tool_call_timeout_sec': tool_call_timeout_sec,
        },
        True,
        app,
        TEST_EXECUTION_CONTEXT,
    )


def _contains_http_status(exc: BaseException, status_code: int) -> bool:
    return any(
        isinstance(leaf, httpx.HTTPStatusError) and leaf.response.status_code == status_code
        for leaf in RuntimeMCPSession._iter_exception_leaves(exc)
    )


async def _close_session(session: RuntimeMCPSession) -> None:
    await session.exit_stack.aclose()


@pytest.mark.asyncio
async def test_remote_transport_real_streamable_http_success_keeps_session_usable():
    async with _transport_server(200) as (probe, url):
        session = _session(url)
        try:
            await session._init_remote_server()
            assert session.session is not None
            tools = await session.session.list_tools()
            assert [tool.name for tool in tools.tools] == ['echo']
            assert probe.streamable_posts >= 2
            assert probe.streamable_messages[:2] == ['initialize', 'notifications/initialized']
            assert 'tools/list' in probe.streamable_messages
            assert probe.sse_gets == 0
        finally:
            await _close_session(session)


@pytest.mark.asyncio
async def test_remote_transport_tool_timeout_does_not_poison_session():
    async with _transport_server(200) as (probe, url):
        session = _session(url, tool_call_timeout_sec=0.05)
        try:
            await session._init_remote_server()

            with pytest.raises(MCPToolCallTimeoutError, match='timed out after 0.05 seconds'):
                await session.invoke_mcp_tool('hang', {})

            result = await session.invoke_mcp_tool('health_check', {})

            assert result[0].text == 'healthy'
            assert probe.streamable_messages.count('tools/call') == 2
        finally:
            await _close_session(session)


@pytest.mark.asyncio
@pytest.mark.parametrize('status_code', [400, 404, 405])
async def test_remote_transport_real_streamable_http_error_falls_back_to_legacy_sse(status_code: int):
    async with _transport_server(status_code) as (probe, url):
        session = _session(url)
        try:
            await session._init_remote_server()
            assert session.session is not None
            assert probe.streamable_posts == 1
            assert probe.sse_gets == 1
            assert 'initialize' in probe.sse_messages
        finally:
            await _close_session(session)


@pytest.mark.asyncio
@pytest.mark.parametrize('status_code', [401, 403, 406, 415, 429, 500])
async def test_remote_transport_real_non_compatibility_error_does_not_fallback(status_code: int):
    async with _transport_server(status_code) as (probe, url):
        session = _session(url)
        try:
            with pytest.raises(BaseException) as exc_info:
                await session._init_remote_server()
            assert _contains_http_status(exc_info.value, status_code)
            assert probe.streamable_posts == 1
            assert probe.sse_gets == 0
        finally:
            await _close_session(session)


def test_remote_transport_extracts_oauth_resource_metadata_from_bearer_challenge():
    request = httpx.Request('POST', 'https://mcp.example/mcp')
    response = httpx.Response(
        401,
        headers={
            'WWW-Authenticate': (
                'Basic realm="MCP", Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"'
            )
        },
        request=request,
    )

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        response.raise_for_status()

    challenge = RuntimeMCPSession._extract_oauth_challenge(exc_info.value)

    assert challenge is not None
    assert challenge.resource_metadata_url == 'https://mcp.example/.well-known/oauth-protected-resource'


@pytest.mark.asyncio
async def test_remote_transport_oauth_challenge_sets_non_retryable_authorization_state():
    headers = {
        'WWW-Authenticate': 'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"'
    }
    async with _transport_server(401, headers) as (probe, url):
        session = _session(url)

        await asyncio.wait_for(session._lifecycle_loop_with_retry(), timeout=2)

        assert session.status == MCPSessionStatus.ERROR
        assert session.error_phase == MCPSessionErrorPhase.OAUTH_REQUIRED
        assert session.retry_count == 1
        assert session._ready_event.is_set()
        assert probe.streamable_posts == 1
        assert probe.sse_gets == 0


@pytest.mark.asyncio
async def test_remote_transport_real_timeout_does_not_fallback():
    async with _transport_server(None) as (probe, url):
        session = _session(url, timeout=0.05)
        try:
            with pytest.raises(BaseException) as exc_info:
                await session._init_remote_server()
            assert any(
                isinstance(leaf, httpx.TimeoutException)
                for leaf in RuntimeMCPSession._iter_exception_leaves(exc_info.value)
            )
            assert probe.streamable_posts == 1
            assert probe.sse_gets == 0
        finally:
            probe.release_streamable_request.set()
            await _close_session(session)


@pytest.mark.asyncio
@pytest.mark.parametrize('error_type', [httpx.ConnectError, httpx.ConnectTimeout])
async def test_remote_transport_connection_errors_do_not_fallback(error_type: type[httpx.RequestError]):
    request = httpx.Request('POST', 'https://unreachable.invalid/mcp')
    error = error_type('connection failed', request=request)
    session = _session(str(request.url))
    session._init_streamable_http_server = AsyncMock(side_effect=error)
    session._init_sse_server = AsyncMock()

    with pytest.raises(type(error)) as exc_info:
        await session._init_remote_server()

    assert exc_info.value is error
    session._init_sse_server.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_transport_external_cancellation_is_not_converted_to_sse_fallback():
    async with _transport_server(None) as (probe, url):
        session = _session(url)
        task = asyncio.create_task(session._init_remote_server())
        await asyncio.wait_for(probe.streamable_request_started.wait(), timeout=2)
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
            assert probe.sse_gets == 0
        finally:
            probe.release_streamable_request.set()
            await _close_session(session)


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (httpx.ConnectError('secret host'), 'connection_unreachable'),
        (httpx.ReadTimeout('secret URL'), 'connection_timeout'),
        (TimeoutError('secret command'), 'connection_timeout'),
        (RuntimeError('secret environment'), 'runtime_error'),
        (
            httpx.HTTPStatusError(
                'secret response',
                request=httpx.Request('POST', 'https://example.test/?token=secret'),
                response=httpx.Response(403),
            ),
            'http_403',
        ),
    ],
)
def test_public_error_category_does_not_expose_exception_details(error, expected):
    grouped = ExceptionGroup('secret outer exception', [error])
    assert RuntimeMCPSession._classify_public_error(grouped) == expected


@pytest.mark.asyncio
async def test_remote_transport_closed_stream_reconnects_on_next_tool_call():
    """A dead transport leaves the cached session with closed streams.

    The MCP client's streamable-HTTP/SSE writers swallow their own errors and
    close the session streams in ``finally``, so the lifecycle loop keeps a
    "connected" session whose every call raises a bare ``ClosedResourceError``.
    The next tool call must rebuild the session instead of failing until some
    unrelated event restarts it.
    """
    async with _transport_server(200) as (probe, url):
        session = _session(url)
        try:
            await session.start()
            assert session.status == MCPSessionStatus.CONNECTED
            dead_session = session.session
            assert dead_session is not None

            # Same end state as the transport writer's ``finally`` block.
            await dead_session._write_stream.aclose()

            result = await session.invoke_mcp_tool('health_check', {})

            assert result[0].text == 'healthy'
            assert session.session is not dead_session
            assert session.status == MCPSessionStatus.CONNECTED
            assert probe.streamable_messages.count('initialize') >= 2
        finally:
            await session.shutdown()


@pytest.mark.asyncio
async def test_remote_transport_survives_multiple_caller_reconnects():
    async with _transport_server(200) as (probe, url):
        session = _session(url)
        try:
            await session.start()
            assert session.status == MCPSessionStatus.CONNECTED

            # 1st drop + caller reconnect
            await session.session._write_stream.aclose()
            result1 = await session.invoke_mcp_tool('health_check', {})
            assert result1[0].text == 'healthy'
            assert session.status == MCPSessionStatus.CONNECTED

            # 2nd drop + caller reconnect
            await session.session._write_stream.aclose()
            result2 = await session.invoke_mcp_tool('health_check', {})
            assert result2[0].text == 'healthy'
            assert session.status == MCPSessionStatus.CONNECTED
            assert len(session.get_tools()) > 0
            assert probe.streamable_messages.count('initialize') == 3
        finally:
            await session.shutdown()


@pytest.mark.asyncio
async def test_remote_transport_staggered_concurrent_caller_reconnect_rebuilds_once():
    async with _transport_server(200) as (probe, url):
        session = _session(url, tool_call_timeout_sec=2)
        both_observed_failure = asyncio.Event()
        replacement_init_started = asyncio.Event()
        release_replacement_init = asyncio.Event()
        try:
            await session.start()
            assert session.status == MCPSessionStatus.CONNECTED
            dead_session = session.session
            assert dead_session is not None

            orig_trigger_reconnect = session._trigger_reconnect
            orig_init_remote_server = session._init_remote_server
            trigger_entries = 0

            async def gated_trigger_reconnect() -> bool:
                nonlocal trigger_entries
                trigger_entries += 1
                caller_index = trigger_entries
                if trigger_entries == 2:
                    session._trigger_reconnect = orig_trigger_reconnect  # type: ignore[method-assign]
                    both_observed_failure.set()
                await asyncio.wait_for(both_observed_failure.wait(), timeout=2)

                if caller_index == 2:
                    await asyncio.wait_for(replacement_init_started.wait(), timeout=2)
                    reconnected_event = session._reconnected_event
                    assert reconnected_event is not None and not reconnected_event.is_set()
                    orig_wait = reconnected_event.wait

                    async def tracked_wait() -> bool:
                        reconnected_event.wait = orig_wait  # type: ignore[method-assign]
                        release_replacement_init.set()
                        return await orig_wait()

                    reconnected_event.wait = tracked_wait  # type: ignore[method-assign]

                return await orig_trigger_reconnect()

            async def gated_init_remote_server() -> None:
                session._init_remote_server = orig_init_remote_server  # type: ignore[method-assign]
                replacement_init_started.set()
                await asyncio.wait_for(release_replacement_init.wait(), timeout=2)
                await orig_init_remote_server()

            session._trigger_reconnect = gated_trigger_reconnect  # type: ignore[method-assign]
            session._init_remote_server = gated_init_remote_server  # type: ignore[method-assign]

            await dead_session._write_stream.aclose()

            result1, result2 = await asyncio.gather(
                session.invoke_mcp_tool('health_check', {}),
                session.invoke_mcp_tool('health_check', {}),
            )

            assert result1[0].text == 'healthy'
            assert result2[0].text == 'healthy'
            assert session.session is not dead_session
            assert session.status == MCPSessionStatus.CONNECTED
            assert probe.streamable_messages.count('initialize') == 2
        finally:
            both_observed_failure.set()
            replacement_init_started.set()
            release_replacement_init.set()
            await session.shutdown()


@pytest.mark.asyncio
async def test_remote_transport_dropped_tool_call_fails_fast_and_reconnects():
    """LANG-877: a transport error on a tool-call POST must not hang the call.

    The MCP SDK cancels the lifecycle task that owns its TaskGroup and never
    answers the pending request. Before the fix the call waited for the full
    per-call timeout (which then consumed the whole Runner deadline) and the
    retry loop exited, leaving the server without tools until someone pressed
    "test" in the UI.
    """
    async with _transport_server(200) as (probe, url):
        session = _session(url, tool_call_timeout_sec=300)
        session._RETRY_DELAYS = [0, 0, 0]
        try:
            await session.start()
            assert session.status == MCPSessionStatus.CONNECTED

            with pytest.raises(MCPConnectionLostError, match='connection was lost'):
                await asyncio.wait_for(session.invoke_mcp_tool('drop', {}), timeout=10)

            async def reconnected() -> None:
                while not (
                    session.status == MCPSessionStatus.CONNECTED and session.session is not None and session.functions
                ):
                    await asyncio.sleep(0.02)

            await asyncio.wait_for(reconnected(), timeout=10)
            assert session._lifecycle_task is not None and not session._lifecycle_task.done()
            assert [tool.name for tool in session.get_tools()] == ['echo']

            result = await session.invoke_mcp_tool('health_check', {})
            assert result[0].text == 'healthy'
            assert probe.streamable_messages.count('initialize') >= 2
        finally:
            await session.shutdown()


@pytest.mark.asyncio
async def test_remote_transport_non_ascii_header_is_a_config_error():
    """LANG-877: a non-ASCII header (e.g. pasted placeholder text) is not retried as a URL problem."""
    async with _transport_server(200) as (probe, url):
        session = _session(url)
        session.server_config['headers'] = {'Authorization': 'Bearer 在这里填写令牌'}
        backoff = AsyncMock()
        session._sleep_with_execution_fence = backoff  # type: ignore[method-assign]
        try:
            with pytest.raises(Exception):
                await session.start()
            assert session.status == MCPSessionStatus.ERROR
            assert session.error_phase == MCPSessionErrorPhase.CONFIG_ERROR
            assert 'non-ASCII' in (session.error_message or '')
            assert backoff.await_count == 0
            assert probe.streamable_posts == 0
        finally:
            await session.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('header_value', 'code'),
    [
        ('OAuth ', 'header_missing_token'),
        ('Bearer', 'header_missing_token'),
        ('Bearer abc\r\nX-Injected: 1', 'header_invalid_char'),
        ('Bearer 在这里填写令牌', 'header_non_ascii'),
    ],
)
async def test_remote_transport_invalid_header_exposes_safe_error_code(header_value, code):
    """LANG-936: unusable headers fail fast with a localizable code and never echo the value."""
    async with _transport_server(200) as (probe, url):
        session = _session(url)
        session.server_config['headers'] = {'Authorization': header_value}
        backoff = AsyncMock()
        session._sleep_with_execution_fence = backoff  # type: ignore[method-assign]
        try:
            with pytest.raises(Exception):
                await session.start()
            info = session.get_runtime_info_dict()
            assert session.error_phase == MCPSessionErrorPhase.CONFIG_ERROR
            assert info['error_code'] == code
            assert header_value.strip() not in (session.error_message or '')
            assert backoff.await_count == 0
            assert probe.streamable_posts == 0
        finally:
            await session.shutdown()


@pytest.mark.asyncio
async def test_remote_transport_strips_whitespace_around_header_values():
    """LANG-936: a pasted token with surrounding spaces is sent trimmed instead of failing in h11."""
    async with _transport_server(200) as (probe, url):
        session = _session(url)
        session.server_config['headers'] = {'Authorization': ' Bearer token-123 '}
        try:
            await session.start()
            assert session.status == MCPSessionStatus.CONNECTED
            assert probe.streamable_posts >= 1
        finally:
            await session.shutdown()


@pytest.mark.asyncio
async def test_remote_request_headers_prefers_oauth_access_token():
    session = _session('https://mcp.example.com/sse')
    session.server_config['headers'] = {'Authorization': 'Bearer static-token', 'X-Trace': '1'}
    session.ap.mcp_service = SimpleNamespace(get_oauth_access_token=AsyncMock(return_value='oauth-access-token'))

    headers = await session._remote_request_headers()

    assert headers['Authorization'] == 'Bearer oauth-access-token'
    assert headers['X-Trace'] == '1'
    session.ap.mcp_service.get_oauth_access_token.assert_awaited_once_with(
        TEST_EXECUTION_CONTEXT,
        session.server_config,
    )


@pytest.mark.asyncio
async def test_remote_request_headers_keep_static_headers_without_oauth_token():
    session = _session('https://mcp.example.com/sse')
    session.server_config['headers'] = {'Authorization': 'Bearer static-token'}
    session.ap.mcp_service = SimpleNamespace(get_oauth_access_token=AsyncMock(return_value=None))

    headers = await session._remote_request_headers()

    assert headers == {'Authorization': 'Bearer static-token'}
