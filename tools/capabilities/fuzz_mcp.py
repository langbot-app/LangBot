"""Loopback Streamable HTTP peer for the external MCP loader contract."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from uuid import uuid4


RESOURCE_URI = 'fixture://fuzz/document'
RESOURCE_TEXT = 'Local MCP fixture text.'


@contextmanager
def loopback_mcp():
    methods = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, payload=None, session=None):
            content = b'' if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            if session:
                self.send_header('Mcp-Session-Id', session)
            if payload is not None:
                self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            # This server has no unsolicited server-to-client event stream.
            self.reply(405)

        def do_DELETE(self):
            self.reply(200)

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            method = message['method']
            methods.append(method)
            params = message.get('params', {})
            session = self.headers.get('Mcp-Session-Id')
            if method == 'notifications/initialized':
                self.reply(202, session=session)
                return
            response = {'jsonrpc': '2.0', 'id': message['id']}
            if method == 'initialize':
                session = uuid4().hex
                result = {
                    'protocolVersion': params['protocolVersion'],
                    'serverInfo': {'name': 'loopback', 'version': '1'},
                    'capabilities': {'tools': {}, 'resources': {}},
                }
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                result = {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]}
            elif method == 'tools/call' and params.get('name') == 'echo':
                result = {'content': [{'type': 'text', 'text': str(params.get('arguments', {}).get('text', ''))}]}
            elif method == 'resources/list':
                result = {'resources': [{'name': 'document', 'uri': RESOURCE_URI, 'mimeType': 'text/plain'}]}
            elif method == 'resources/templates/list':
                result = {'resourceTemplates': [{'name': 'document', 'uriTemplate': 'fixture://fuzz/{name}'}]}
            elif method == 'resources/read' and params.get('uri') == RESOURCE_URI:
                result = {'contents': [{'uri': RESOURCE_URI, 'mimeType': 'text/plain', 'text': RESOURCE_TEXT}]}
            else:
                response['error'] = {'code': -32601, 'message': 'Unknown fixture method or resource'}
                self.reply(200, response, session)
                return
            self.reply(200, {**response, 'result': result}, session)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/mcp', methods
        finally:
            server.shutdown()
            worker.join()
