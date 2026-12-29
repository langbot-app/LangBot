"""Telegram SDK transport for the isolated commands browser suite."""

import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

from telegram import ext
from telegram.request import BaseRequest


class MenuRequest(BaseRequest):
    """In-memory Bot API. Never open a socket or return an incoming update."""

    @property
    def read_timeout(self):
        return 5.0

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        endpoint = urlsplit(url)
        if endpoint.hostname != '127.0.0.1' or method.upper() != 'POST':
            raise AssertionError('Unexpected Telegram transport destination')
        action = endpoint.path.rsplit('/', 1)[-1]
        status = 200
        if action == 'getMe':
            result = {'id': 42, 'is_bot': True, 'first_name': 'Parcel desk', 'username': 'parcel_desk_bot'}
        elif action == 'deleteWebhook':
            result = True
        elif action == 'getUpdates':
            await asyncio.sleep(0.2)
            result = []
        elif action == 'setMyCommands':
            events = Path.cwd() / 'command-requests.jsonl'
            fields = request_data.json_parameters
            commands = json.loads(fields['commands'])
            assert json.loads(fields['scope']) == {'type': 'default'}
            # Store only the selected names and locale. The marker survives
            # a Core restart, so only the first startup sync is rejected.
            accepted = events.exists()
            with events.open('a') as out:
                print(
                    json.dumps(
                        {
                            'accepted': accepted,
                            'locale': fields.get('language_code', ''),
                            'commands': [row['command'] for row in commands],
                            'has_descriptions': all(row['description'].strip() for row in commands),
                        }
                    ),
                    file=out,
                )
            if not accepted:
                return 400, json.dumps(
                    {'ok': False, 'error_code': 400, 'description': 'Bad Request: fixture rejected the menu'}
                ).encode()
            result = True
        else:
            raise AssertionError('Unexpected Telegram API method')
        return status, json.dumps({'ok': True, 'result': result}).encode()


def install():
    """Inject only the supported SDK transports before the adapter is loaded."""

    class OfflineBuilder(ext.ApplicationBuilder):
        def __init__(self):
            super().__init__()
            self.base_url('http://127.0.0.1:9/bot')
            self.base_file_url('http://127.0.0.1:9/file/bot')
            self.request(MenuRequest())
            self.get_updates_request(MenuRequest())

    ext.ApplicationBuilder = OfflineBuilder
