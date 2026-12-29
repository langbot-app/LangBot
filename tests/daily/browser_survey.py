"""Record synthetic survey deliveries at a loopback-only Space peer."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread


@contextmanager
def space():
    # The process manager directs both survey and telemetry traffic here.
    # Ignore unrelated telemetry. Keep only the fields under test in memory.
    events, replies, dismissed, feedback = [], [], [], []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            status, data = 200, {}
            if self.path.startswith('/api/v1/survey/'):
                item = json.loads(body)
                name = self.path.rsplit('/', 1)[1]
                if name == 'pending':
                    event = item['event']
                    events.append((event, item['workspace_id']))
                    data = {
                        'survey': {
                            'survey_id': event,
                            'version': 1,
                            'title': {'en_US': 'Service desk'},
                            'description': {},
                            'questions': [
                                {
                                    'id': 'note',
                                    'type': 'text',
                                    'title': {'en_US': 'What could we improve?'},
                                    'required': True,
                                    'placeholder': {'en_US': 'Your feedback'},
                                }
                            ],
                        }
                    }
                elif name == 'respond':
                    replies.append((item['workspace_id'], item['survey_id'], item['answers'], item['completed']))
                    if len(replies) == 1:
                        status = 503
                elif name == 'dismiss':
                    dismissed.append((item['workspace_id'], item['survey_id']))
                elif name == 'feedback':
                    feedback.append((item['workspace_id'], item['content'], item['attachments']))
            payload = json.dumps({'code': 0, 'data': data}).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(('127.0.0.1', 0), Peer) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {'SPACE__URL': f'http://127.0.0.1:{server.server_port}'}
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()

    first, milestone = events
    workspace = first[1]
    assert workspace and first[0] == 'first_bot_response_success'
    assert milestone == ('bot_response_success_20', workspace)
    assert replies == [(workspace, first[0], {'note': 'Route orders 北区'}, True)] * 2
    assert dismissed == [(workspace, milestone[0])]
    assert feedback == [(workspace, 'Improve routing', [])]
