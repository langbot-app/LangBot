"""Run file-capable vendor plugins end to end, using loopback upstream and channel peers."""

from __future__ import annotations

import base64
import email.parser
import email.policy
import http.server
import json
import threading
from contextlib import contextmanager
from io import BytesIO

import pytest

from tests.e2e.test_codex_video_delivery import _assert_workbook, _create_runner_bot, _wait, _webhook_payload, feishu  # noqa: F401
from tests.e2e.test_external_runners_protocol_e2e import deployment, ensure_plugin_installed  # noqa: F401
from tests.e2e.utils import codex_order_app_server as workbooks

pytestmark = pytest.mark.e2e
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
FILE_PATH = '/files/330fd089-5c72-408e-b7b2-5da1f3ff241c/file-preview'


@contextmanager
def workbook_service():
    received = []
    outputs = []

    def summarize(data):
        received.append(data)
        out = BytesIO()
        workbooks.summarize(BytesIO(data), out)
        outputs.append(out.getvalue())
        return outputs[-1]

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, mime, data, filename=None):
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            if filename:
                self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.split('?')[0] == FILE_PATH and outputs and not self.headers.get('Authorization'):
                return self.send(200, XLSX, outputs[-1], 'summary.xlsx')
            self.send_error(404)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            if self.path == '/webhook':
                (item,) = json.loads(raw)['binary'].values()
                data = base64.b64decode(item['data'], validate=True)
                return self.send(200, XLSX, summarize(data), 'summary.xlsx')
            if self.headers.get('Authorization') != 'Bearer fixture':
                return self.send_error(403)
            if self.path == '/v1/files/upload':
                header = f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode()
                form = email.parser.BytesParser(policy=email.policy.default).parsebytes(header + raw)
                (part,) = [p for p in form.iter_parts() if p.get_param('name', header='content-disposition') == 'file']
                summarize(part.get_payload(decode=True))
                return self.send(201, 'application/json', b'{"id":"uploaded-orders"}')
            if self.path == '/v1/chat-messages':
                request = json.loads(raw)
                if not any(f.get('upload_file_id') == 'uploaded-orders' for f in request.get('files', [])):
                    return self.send_error(400)
                artifact = {
                    'id': '330fd089-5c72-408e-b7b2-5da1f3ff241c',
                    'type': 'document',
                    'belongs_to': 'assistant',
                    'url': FILE_PATH + '?timestamp=1&nonce=qa&sign=fixture',
                    'filename': 'summary.xlsx',
                    'mime_type': XLSX,
                }
                events = [
                    {'event': 'message', 'answer': 'Workbook ready'},
                    {'event': 'message_file', **artifact},
                    {'event': 'message_end', 'files': [artifact]},
                ]
                data = ''.join('data: ' + json.dumps(event) + '\n\n' for event in events).encode()
                return self.send(200, 'text/event-stream', data)
            self.send_error(404)

    peer = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{peer.server_port}', received, outputs
    finally:
        peer.shutdown()
        peer.server_close()
        thread.join()


@pytest.mark.parametrize(
    ('plugin', 'component', 'target'), [('n8n-agent', 'N8nAgent', 'pipeline'), ('dify-agent', 'DifyAgent', 'agent')]
)
def test_remote_workbook_round_trip(deployment, feishu, plugin, component, target):  # noqa: F811
    root, work, client, token, env, *_ = deployment
    directory = work / (plugin + '-files')
    directory.mkdir()
    runner = ensure_plugin_installed(root, directory, client, token, env, plugin)

    with workbook_service() as (base, received, outputs):
        config = (
            {'webhook-url': base + '/webhook'}
            if plugin == 'n8n-agent'
            else {'base-url': base + '/v1', 'api-key': 'fixture'}
        )
        bot = _create_runner_bot(
            client, {'Authorization': f'Bearer {token}'}, config, feishu, 'lark-omni', target, plugin, runner_id=runner
        )
        group, message, key = f'oc_{component}', f'om_{component}', f'file_v3_{component}'
        original = workbooks.order_book([31, 14, 18])
        feishu.workbooks[f'/open-apis/im/v1/messages/{message}/resources/{key}?type=file'] = original
        event = _webhook_payload(message, group, 'group', 'file', {'file_key': key, 'file_name': 'orders.xlsx'})
        response = client.post(f'/bots/{bot}', json=event, timeout=90)
        assert response.status_code == 200, response.text
        (out,) = _wait(lambda: [key for to, key in feishu.file_replies if to in (group, message)])
        assert received == [original]
        name, data = feishu.uploads[out]
        assert name == 'summary.xlsx' and outputs == [data]
        _assert_workbook(original, data, 63)
