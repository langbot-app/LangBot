"""Zalo's unified webhook transport. Only trust the instance's public API prefix."""

import asyncio
import hmac
import json
import secrets
from urllib.parse import urlsplit

import quart

from .client import ZaloClient

MAX_BODY_BYTES = 1024 * 1024


def callback_url(api: dict, bot_uuid: str) -> str | None:
    for key in ('webhook_prefix', 'extra_webhook_prefix'):
        prefix = str(api.get(key) or '').strip().rstrip('/')
        parsed = urlsplit(prefix)
        if (
            parsed.scheme == 'https'
            and parsed.hostname
            and parsed.username is None
            and not parsed.query
            and not parsed.fragment
        ):
            return f'{prefix}/bots/{bot_uuid}'
    return None


class ZaloWebhook:
    def __init__(self, runtime, mode: str):
        self.bot_uuid = runtime.bot_entity.uuid
        self.url = callback_url(runtime.ap.instance_config.data.get('api', {}), self.bot_uuid)
        cloud = getattr(getattr(runtime.ap, 'deployment', None), 'mode', None) == 'cloud'
        self.enabled = mode == 'webhook' or (mode == 'auto' and cloud and bool(self.url))
        if self.enabled and not self.url:
            raise ValueError('Zalo Webhook requires an HTTPS api.webhook_prefix')
        self._secret = secrets.token_hex(32)
        self._ready = False
        self.updates = asyncio.Queue(maxsize=32)

    async def configure(self, client: ZaloClient):
        if not self.url:
            return
        current = (await client.call('getWebhookInfo')).get('url')
        # Do not silently replace another installation's receiver.
        if current and current != self.url:
            raise ValueError('Zalo Webhook URL conflict')
        if self.enabled:
            await client.call('setWebhook', url=self.url, secret_token=self._secret)
            self._ready = True
        elif current:
            # An explicit switch back to polling relinquishes just this bot's registration.
            await client.call('deleteWebhook')

    def stop(self):
        self._ready = False
        if self.updates.empty():
            self.updates.put_nowait(None)

    async def receive(self, bot_uuid: str, path: str, request):
        if path or bot_uuid != self.bot_uuid or not self.enabled:
            return quart.Response(status=404)
        if request.method != 'POST':
            return quart.Response(status=405)
        if not self._ready:
            return quart.Response(status=503)
        token = request.headers.get('X-Bot-Api-Secret-Token', '')
        if not hmac.compare_digest(token.encode(), self._secret.encode()):
            return quart.Response(status=401)
        if not request.is_json:
            return quart.Response(status=415)
        if (request.content_length or 0) > MAX_BODY_BYTES:
            return quart.Response(status=413)
        body = bytearray()
        try:
            async with asyncio.timeout(10):
                async for chunk in request.body:
                    if len(body) + len(chunk) > MAX_BODY_BYTES:
                        return quart.Response(status=413)
                    body.extend(chunk)
            data = await asyncio.to_thread(json.loads, body)
        except TimeoutError:
            return quart.Response(status=408)
        except (ValueError, RecursionError):
            return quart.Response(status=400)
        if isinstance(data, dict) and data.get('ok') is True:
            data = data.get('result')
        if not isinstance(data, dict) or not isinstance(data.get('event_name'), str):
            return quart.Response(status=400)
        if data['event_name'].startswith('message.'):
            message = data.get('message')
            if (
                not isinstance(message, dict)
                or not message.get('message_id')
                or not isinstance(message.get('chat'), dict)
                or not message['chat'].get('id')
                or not isinstance(message.get('from'), dict)
                or not message['from'].get('id')
                or not isinstance(message.get('date'), (int, float))
            ):
                return quart.Response(status=400)
        if not self._ready or self.updates.full():
            return quart.Response(status=503)
        self.updates.put_nowait(data)
        return quart.Response('OK', status=200)
