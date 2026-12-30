"""A stateless Streamable HTTP responder inside the disposable connected Core."""

import json
from pathlib import Path

import httpx


def install():
    """Keep MCP discovery on the real SDK while answering one synthetic HTTPS URL in memory."""
    local = httpx.AsyncHTTPTransport.handle_async_request
    events = Path.cwd() / 'mcp-events.txt'
    tool = {
        'name': 'parcel_window',
        'description': 'Find the delivery window',
        'inputSchema': {'type': 'object', 'properties': {'depot': {'type': 'string'}}, 'required': ['depot']},
    }

    def respond(request):
        # As in tools/capabilities/fuzz_mcp.py, let the client negotiate its
        # protocol version and discover the tools using normal JSON-RPC calls.
        if request.method != 'POST':
            return httpx.Response(405)
        message = json.loads(request.content)
        method = message['method']
        with events.open('a') as output:
            print(method, file=output)
        if method == 'notifications/initialized':
            return httpx.Response(202)
        if method == 'initialize':
            result = {
                'protocolVersion': message['params']['protocolVersion'],
                'serverInfo': {'name': 'parcel-desk', 'version': '1.0'},
                'capabilities': {'tools': {}, 'resources': {}},
            }
        elif method == 'tools/list':
            result = {'tools': [tool]}
        elif method == 'resources/list':
            result = {'resources': []}
        elif method == 'resources/templates/list':
            result = {'resourceTemplates': []}
        elif method == 'ping':
            result = {}
        else:
            raise AssertionError('Unexpected MCP request during sharing')
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': message['id'], 'result': result})

    peer = httpx.MockTransport(respond)

    async def handle(transport, request):
        if request.url.host in {'127.0.0.1', '::1', 'localhost'}:
            return await local(transport, request)
        if str(request.url) == 'https://parcel.example.test/mcp':
            return await peer.handle_async_request(request)
        raise httpx.ConnectError('No connected fixture for external request', request=request)

    httpx.AsyncHTTPTransport.handle_async_request = handle
