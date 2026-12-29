"""Offline platform menus, upgrade decisions and a pre-plugin Chat fixture."""

from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import sqlite3
from threading import Thread
from urllib.parse import urlsplit

from tests.daily.browser_support import add_chat_model, add_provider, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api


def _database(tmp_path):
    path = (tmp_path / 'core/data/langbot.db').resolve(strict=True)
    assert path.is_relative_to(tmp_path.resolve())
    return closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True))


@contextmanager
def prepare_chat(client, token, pipeline_id, tmp_path, mock_llm):
    runner = install_local_agent(client, token, tmp_path)
    backend = mock_llm(
        {
            'migration-desk': {
                'steps': [
                    {
                        'expect_prompt': 'Answer for the parcel desk.',
                        'content': 'Dock 42 is open.',
                    }
                ]
            }
        }
    )
    provider = add_provider(client, backend, 'Migration desk')
    model = add_chat_model(client, provider, 'migration-desk')
    path = '/api/v1/pipelines'
    chat = api(client.post(path, json={'name': 'Old parcel desk', 'description': 'Original instructions'}))['uuid']
    original = api(client.get(path + '/' + pipeline_id))['pipeline']['config']
    config = api(client.get(path + '/' + chat))['pipeline']['config']
    config['ai'] = {
        'runner': {'runner': 'local-agent', 'expire-time': 0},
        'local-agent': {
            'model': {'primary': model, 'fallbacks': []},
            'max-round': 10,
            'prompt': [{'role': 'system', 'content': 'Answer for the parcel desk.'}],
            'enable-all-tools': False,
            'tools': [],
            'box-enabled': False,
        },
    }
    workspace = api(client.get('/api/v1/workspaces/current'))['workspace']['uuid']
    # The normal creation API only accepts current configurations. Seed only
    # this new Chat with the historical runner selection in its private DB.
    with _database(tmp_path) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        changed = db.execute(
            'UPDATE legacy_pipelines SET config=? WHERE workspace_uuid=? AND uuid=?',
            (json.dumps(config), workspace, chat),
        )
        assert changed.rowcount == 1
    yield {
        'LANGBOT_OLD_CHAT': chat,
        'LANGBOT_OLD_CHAT_MODEL': model,
        'LANGBOT_OLD_CHAT_RUNNER': runner,
    }
    with _database(tmp_path) as db:
        rows = db.execute(
            'SELECT pipeline_uuid, state, source_snapshot FROM pipeline_migration_snapshots WHERE workspace_uuid=?',
            (workspace,),
        ).fetchall()
    assert [(item[0], item[1]) for item in rows] == [(chat, 'active')]
    assert json.loads(rows[0][2])['config'] == config
    assert api(client.get(path + '/' + pipeline_id))['pipeline']['config'] == original
    (turn,) = backend.records(expected=1)
    assert turn['status'] == 200 and turn['response_complete']
    assert turn['request']['model'] == 'migration-desk'
    assert 'Open the parcel desk' in json.dumps(turn['request']['messages'])


@contextmanager
def _menu_peer():
    # Exercise the adapter's configured API origin without publishing a menu.
    paths = []

    class Menu(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            paths.append(path)
            if path == '/cgi-bin/token':
                result = {'access_token': 'local-menu-only', 'expires_in': 7200}
            elif path == '/cgi-bin/menu/get':
                result = {'errcode': 46003, 'errmsg': 'menu does not exist'}
            else:
                self.send_error(404)
                return
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            paths.append(urlsplit(self.path).path)
            self.send_error(405)

    with ThreadingHTTPServer(('127.0.0.1', 0), Menu) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    assert set(paths) == {'/cgi-bin/token', '/cgi-bin/menu/get'}
    assert paths.count('/cgi-bin/menu/get') >= 2


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    base = '/api/v1/platform/bots'
    bot = api(
        client.post(
            base,
            json={
                'name': 'Inherited desk',
                'adapter': 'http_bot',
                'enable': False,
                'adapter_config': {},
                'event_bindings': [
                    {
                        'id': 'chat',
                        'event_pattern': 'message.received',
                        'target_type': 'pipeline',
                        'target_uuid': pipeline_id,
                        'policy': {'output': {'misc': {'at-sender': True}}},
                    }
                ],
            },
        )
    )['uuid']
    workspace = api(client.get('/api/v1/workspaces/current'))['workspace']['uuid']
    with _database(tmp_path) as db, db:
        for stage, report in {
            '0059': {
                'bots': [bot],
                'route_overrides': [{'bot_uuid': bot, 'route_id': 'chat', 'chat_uuid': pipeline_id}],
            },
            'commands': {'original_prefixes': ['!']},
        }.items():
            db.execute(
                'INSERT INTO workspace_metadata (workspace_uuid,key,value) VALUES (?,?,?) '
                'ON CONFLICT(workspace_uuid,key) DO UPDATE SET value=excluded.value',
                (workspace, 'message_policy_upgrade:' + stage, json.dumps(report)),
            )
    with _menu_peer() as origin:
        account = api(
            client.post(
                base,
                json={
                    'name': 'Local account',
                    'adapter': 'officialaccount-omni',
                    'enable': False,
                    'adapter_config': {
                        'AppID': 'local-only',
                        'AppSecret': secrets.token_urlsafe(24),
                        'Mode': 'drop',
                        'token': secrets.token_urlsafe(16),
                        'EncodingAESKey': secrets.token_urlsafe(32),
                        'api_base_url': origin,
                    },
                },
            )
        )['uuid']
        endpoint = base + '/' + account
        assert api(client.get(endpoint))['bot']['adapter_config'].get('api_base_url') == origin
        api(client.put(endpoint, json={'enable': True}))
        yield {'LANGBOT_UPGRADE_BOT': bot, 'LANGBOT_MENU_BOT': account}
    saved = api(client.get(base + '/' + bot))['bot']
    assert not saved['enable']
    assert {'!', '！'} <= set(saved['command_settings']['prefixes'])
    checks = api(client.get(base + '/_/upgrade-checks'))['items']
    assert checks and all(item['confirmed'] for item in checks)
    with _database(tmp_path) as db:
        (ack,) = db.execute(
            'SELECT value FROM workspace_metadata WHERE workspace_uuid=? AND key=?',
            (workspace, 'message_policy_upgrade:confirmed'),
        ).fetchone()
    assert {item['id'] for item in checks} <= set(json.loads(ack))
