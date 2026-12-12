"""GWPad HTTP and WebSocket transport. Only configured origins receive credentials."""

import asyncio
import base64
import json
from typing import Literal, overload
from urllib.parse import urlsplit

import aiohttp

from langbot.pkg.utils import httpclient

CLOUD_API = 'https://api.gwpad.com/v1'


class GWPadError(RuntimeError):
    """Safe to display without exposing response bodies or WebSocket tickets."""


def endpoint(value: str, path: str, schemes: tuple[str, ...]) -> str:
    url = urlsplit(value.strip().rstrip('/'))
    if (
        url.scheme not in schemes
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or url.path not in ('', path)
        or any(c.isspace() or c == '\\' for c in url.netloc)
    ):
        raise ValueError(f'GWPad expects {schemes[0]}://host[:port]{path} without credentials or query parameters')
    if url.port == 0:
        raise ValueError('Invalid GWPad port')
    return f'{url.scheme}://{url.netloc}{path}'


def unpack(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise GWPadError('Invalid GWPad response')
    code = payload.get('Code')
    if code != 0 or payload.get('Success') is not True:
        reason = payload.get('CodeValue')
        if reason in (
            'MESSAGE_REFERENCE_UNSUPPORTED',
            'MESSAGE_REFERENCE_CONTEXT_MISMATCH',
            'MESSAGE_REFERENCE_SOURCE_MISSING',
            'IMAGE_DELIVERY_UNCERTAIN',
            'IMAGE_UPLOAD_INCOMPLETE',
            'IMAGE_UPLOAD_TIMEOUT',
        ):
            raise GWPadError(reason)
        raise GWPadError(f'GWPad request failed (Code {code if isinstance(code, int) else "unknown"})')
    data = payload.get('Data')
    if data is not None and not isinstance(data, dict):
        raise GWPadError('Invalid GWPad response data')
    return data or {}


class GWPadClient:
    def __init__(self, config: dict):
        mode = config.get('mode', 'local')
        token = (config.get('access_token') or '').strip()
        if mode not in ('local', 'cloud') or not token or any(c.isspace() for c in token):
            raise ValueError('GWPad requires local or cloud mode and an account access token')
        api = (config.get('api_url') or '').strip()
        ws = (config.get('websocket_url') or '').strip()
        if mode == 'cloud':
            self.api = endpoint(api or CLOUD_API, '/v1', ('https',))
            self.ws = endpoint(ws or f'wss://{urlsplit(self.api).netloc}', '/ws/sync', ('wss',))
            self._headers = {'X-Cloud-Access-Token': token}
        else:
            self.api = endpoint(api, '/api', ('http', 'https'))
            self.ws = endpoint(ws, '/ws/sync', ('ws', 'wss'))
            self._headers = {'X-Access-Token': token}

    @overload
    async def request(self, path: str, body: dict | None = None, *, binary: Literal[False] = False) -> dict: ...

    @overload
    async def request(self, path: str, body: dict, *, binary: Literal[True]) -> bytes: ...

    async def request(self, path: str, body: dict | None = None, *, binary: bool = False) -> dict | bytes:
        # State-changing requests must never be retried on ambiguous transport failure.
        try:
            async with httpclient.get_session().request(
                'GET' if body is None else 'POST',
                self.api + path,
                json=body,
                headers=self._headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=60, connect=10),
            ) as response:
                if response.status != 200:
                    raise GWPadError(f'GWPad {path} returned HTTP {response.status}')
                if binary and response.content_type != 'application/json':
                    data = await httpclient.read_limited(response)
                    if not data or response.content_type == 'text/html':
                        raise GWPadError('Invalid GWPad media response')
                    return data
                payload = unpack(await httpclient.read_json_limited(response))
                if binary:
                    raise GWPadError('Expected binary GWPad media')
                return payload
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise GWPadError(f'GWPad {path} failed ({type(exc).__name__})') from None

    async def account(self) -> str:
        status = await self.request('/Login/GetLoginStatus?autoLogin=false')
        if not status.get('online') or not status.get('wxid'):
            raise GWPadError('Sign in to the account in GWPad first')
        return str(status['wxid'])

    async def connect(self) -> aiohttp.ClientWebSocketResponse:
        data = await self.request('/Runtime/WebSocketTicket', {})
        ticket = data.get('ticket')
        if not isinstance(ticket, str) or not ticket:
            raise GWPadError('Missing GWPad WebSocket ticket')
        async with asyncio.timeout(15):
            return await httpclient.get_session().ws_connect(
                self.ws,
                params={'ticket': ticket},
                heartbeat=25,
                max_msg_size=httpclient.DEFAULT_REMOTE_BODY_LIMIT,
            )

    async def image(self, image: dict, chat: str) -> str:
        for item in image.get('cdn_download_contexts') or []:
            if item.get('variant') not in ('standard', 'original'):
                continue
            if item.get('file_no') and item.get('file_aes_key'):
                try:
                    result = await self.request(
                        '/Tools/CdnDownloadImage',
                        {
                            'file_no': item['file_no'],
                            'file_aes_key': item['file_aes_key'],
                        },
                    )
                    if result.get('Image'):
                        base64.b64decode(result['Image'], validate=True)
                        return result['Image']
                except (GWPadError, ValueError):
                    continue
        ctx = image.get('download_context') or {}
        size = ctx.get('data_len', 0)
        if ctx.get('to_wxid') != chat or not 0 < size <= httpclient.DEFAULT_REMOTE_BODY_LIMIT:
            raise GWPadError('Missing or oversized GWPad image')
        # Advance only by actual bytes returned, never by the requested chunk size.
        buf = bytearray()
        async with asyncio.timeout(60):
            while len(buf) < size:
                length = min(65536, size - len(buf))
                result = await self.request(
                    '/Tools/DownloadImg',
                    {
                        'msg_id': ctx['msg_id'],
                        'to_wxid': chat,
                        'data_len': size,
                        'compress_type': ctx.get('compress_type', 0),
                        'section': {'start_pos': len(buf), 'data_len': length},
                    },
                )
                part = base64.b64decode(result['data']['buffer'], validate=True)
                if result.get('startPos', len(buf)) != len(buf) or not 0 < len(part) <= length:
                    raise GWPadError('Invalid GWPad image chunk')
                buf.extend(part)
        return base64.b64encode(buf).decode('ascii')


def messages(frame: str | bytes) -> list[dict]:
    event = unpack(json.loads(frame))
    if event.get('type') != 'sync_message':
        return []
    batch = event.get('data')
    if not isinstance(batch, dict) or batch.get('schema') != 'wechatpad.message.v2':
        raise GWPadError('Expected wechatpad.message.v2')
    items = batch.get('messages')
    if not isinstance(items, list):
        raise GWPadError('Invalid GWPad message batch')
    return [item for item in items if isinstance(item, dict)]
