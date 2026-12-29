"""A disposable Space consent screen and review inbox for the installed OSS WebUI."""

from collections import Counter
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import secrets
from threading import Thread
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from zipfile import ZipFile

from tests.daily.browser_pluginpages import _delivery_package
from tests.daily.browser_support import add_chat_model, add_provider, create_chat_pipeline, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.runner_runtime import install_plugin


def _fields(content_type, body):
    if content_type.startswith('application/x-www-form-urlencoded'):
        return {key: values[0] for key, values in parse_qs(body.decode(), keep_blank_values=True).items()}
    message = BytesParser(policy=policy.default).parsebytes(f'Content-Type: {content_type}\r\n\r\n'.encode() + body)
    return {
        part.get_param('name', header='content-disposition'): (
            part.get_payload(decode=True) if part.get_filename() else part.get_content()
        )
        for part in message.iter_parts()
    }


def _check_submission(kind, fields):
    if kind == 'plugin':
        assert fields['changelog'] == 'Add parcel receipts'
        with ZipFile(BytesIO(fields['file'])) as package:
            assert b'name: DeliveryDesk' in package.read('manifest.yaml')
            assert b'class DeliveryDesk' in package.read('main.py')
        return
    meta = json.loads(fields['metadata'])
    assert meta['name'] == 'depot-' + kind
    assert 'Parcel desk' in meta['label'].values()
    assert 'Track arrivals' in meta['description'].values()
    if kind == 'skill':
        with ZipFile(BytesIO(fields['file'])) as package:
            assert b'Confirm depot 731.' in package.read('SKILL.md')
            assert package.read('references/route.txt') == b'Dock 94'
    elif kind == 'prompt':
        payload = meta['payload']
        assert payload['kind'] == 'messaging'
        assert payload['messages'] == [{'role': 'system', 'content': 'Track {{ parcel }} at the depot.'}]
        assert [v['name'] for v in payload['variables']] == ['parcel']
    elif kind == 'workflow':
        nodes = {n['id']: n['config'] for n in meta['payload']['graph']['nodes']}
        assert nodes['lookup']['model_uuid'] == ''
        assert nodes['lookup']['prompt'] == 'Check {{ trigger.text }}'
        assert nodes['answer']['text'] == '{{ lookup.text }}'
    elif kind == 'mcp':
        payload = meta['payload']
        assert payload['mode'] == 'remote'
        assert payload['url'] == 'https://parcel.example.test/mcp'
        assert payload['required_inputs'] == []
        (tool,) = payload['tools']
        assert tool['name'] == 'parcel_window'
        assert tool['description'] == 'Find the delivery window'
        assert tool['parameters']['required'] == ['depot']
        assert tool['parameters']['properties']['depot']['type'] == 'string'
    else:
        raise AssertionError('Unexpected review type')


@contextmanager
def _space(email, *, first_use):
    # All identifiers exist only for the lifetime of this loopback peer.
    subject = str(uuid4())
    consents, codes = {}, {}
    exchanged, received, lists = [], [], []
    access = set()
    marketplace = '/api/v1/marketplace/'

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # Never persist consent queries, codes or credentials.
            pass

        def reply(self, data):
            self.respond('application/json', json.dumps({'code': 0, 'data': data}).encode())

        def respond(self, mime, body):
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            if self.headers.get('Authorization') in access:
                return True
            self.send_error(401)
            return False

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == '/auth/authorize':
                redirect = query['redirect_uri'][0]
                dest = urlsplit(redirect)
                if (
                    dest.scheme != 'http'
                    or dest.hostname != '127.0.0.1'
                    or not dest.port
                    or dest.username is not None
                    or dest.password is not None
                    or dest.path != '/auth/space/callback'
                    or dest.fragment
                    or dest.query not in ('', 'mode=bind')
                    or query.get('code_contract') != ['redirect-v1']
                    or not query.get('state')
                ):
                    self.send_error(400)
                    return
                ticket = secrets.token_urlsafe()
                consents[ticket] = (redirect, query['state'][0])
                self.respond(
                    'text/html',
                    (
                        f'<form method="post" action="/approve"><p>{email}</p>'
                        f'<input type="hidden" name="ticket" value="{ticket}">'
                        '<button>Approve local sign-in</button></form>'
                    ).encode(),
                )
            elif url.path == '/api/v1/accounts/me':
                if self.authorized():
                    self.reply({'account': {'uuid': subject, 'email': email}, 'credits': 24})
            elif url.path == '/api/v1/creator/profile':
                if self.authorized():
                    self.reply({'creator': {'slug': 'e2e'}})
            elif url.path == marketplace + 'content-items/mine':
                if self.authorized():
                    lists.append(query['type'][0])
                    self.reply({'items': []})
            elif url.path == marketplace + 'plugins':
                self.reply({'plugins': [], 'total': 0})
            elif url.path == marketplace + 'tags':
                self.reply({'tags': []})
            else:
                self.send_error(404)

        def do_POST(self):
            path = urlsplit(self.path).path
            body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            if path == '/approve':
                redirect, state = consents.pop(parse_qs(body.decode())['ticket'][0])
                code = 'v4_' + secrets.token_urlsafe()
                codes[code] = redirect
                self.send_response(303)
                self.send_header(
                    'Location', redirect + ('&' if '?' in redirect else '?') + urlencode({'code': code, 'state': state})
                )
                self.end_headers()
            elif path == '/api/v1/accounts/oauth/token':
                exchange = json.loads(body)
                redirect = codes.pop(exchange['code'], None)
                if not redirect or exchange.get('redirect_uri') != redirect:
                    self.send_error(400)
                    return
                exchanged.append('bind' if '?' in redirect else 'login')
                token = secrets.token_urlsafe()
                access.add('Bearer ' + token)
                self.reply({'access_token': token, 'refresh_token': secrets.token_urlsafe(), 'expires_in': 3600})
            elif path in (marketplace + 'content-submissions', marketplace + 'plugins/publish'):
                if not self.authorized():
                    return
                fields = _fields(self.headers['Content-Type'], body)
                kind = 'plugin' if path.endswith('/publish') else fields['item_type']
                received.append(kind)
                _check_submission(kind, fields)
                receipt = {
                    'uuid': str(uuid4()),
                    'item_id': 'e2e/depot-' + kind,
                    'status': 'pending',
                    'review_status': 'pending',
                    'version': 1,
                }
                self.reply(receipt if kind == 'plugin' else {'submission': receipt, 'agent_review': False})
            else:
                self.send_error(404)

    with ThreadingHTTPServer(('127.0.0.1', 0), Peer) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f'http://127.0.0.1:{server.server_port}'
            yield {
                'SPACE__URL': origin,
                'SPACE__WEB_URL': origin,
                'SPACE__OAUTH_AUTHORIZE_URL': origin + '/auth/authorize',
                'SPACE__MODELS_GATEWAY_API_URL': origin + '/v1',
            }
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    assert not codes and not consents
    if first_use:
        assert exchanged == ['login', 'login']
        assert not received
    else:
        assert exchanged[0] == 'bind' and exchanged[1:] == ['login'] * 6
        assert Counter(received) == Counter(['prompt', 'skill', 'workflow', 'plugin', 'mcp'])
        assert {'prompt', 'skill', 'workflow', 'mcp'} <= set(lists)


def initial_space():
    return _space('owner@langbot.test', first_use=True)


def space():
    return _space('admin@langbot.test', first_use=False)


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    install_plugin(client, token, _delivery_package(tmp_path), 'plugin:e2e/DeliveryDesk')
    archive = BytesIO()
    with ZipFile(archive, 'w') as bundle:
        bundle.writestr('SKILL.md', '---\nname: depot-skill\ndescription: Freight\n---\n\nConfirm depot 731.')
        bundle.writestr('references/route.txt', 'Dock 94')
    api(
        client.post(
            '/api/v1/skills/install/upload', files={'file': ('depot.zip', archive.getvalue(), 'application/zip')}
        )
    )
    runner = install_local_agent(client, token, tmp_path)
    backend = mock_llm({'parcel-model': {'steps': [{'content': 'Unexpected invocation'}]}})
    model = add_chat_model(client, add_provider(client, backend, 'Receipt provider'), 'parcel-model')
    source = create_chat_pipeline(client, runner, model, 'Parcel instructions')
    path = '/api/v1/pipelines/' + source
    config = api(client.get(path))['pipeline']['config']
    original = [{'role': 'system', 'content': 'Answer in English.'}]
    config['ai']['runner_config'][runner]['prompt'] = original
    api(client.put(path, json={'config': config}))
    yield {'LANGBOT_PARCEL_PIPELINE': source, 'LANGBOT_PARCEL_MODEL': model}
    assert api(client.get(path))['pipeline']['config']['ai']['runner_config'][runner]['prompt'] == original
    assert not backend.records(), 'Reviewing shared content must not invoke the model'
    methods = (tmp_path / 'core/mcp-events.txt').read_text().splitlines()
    assert methods[:3] == ['initialize', 'notifications/initialized', 'tools/list'], methods
    assert 'tools/call' not in methods
