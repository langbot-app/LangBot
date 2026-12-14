"""GWPad HTTP and WebSocket transport. Only configured origins receive credentials."""

import asyncio
import base64
import json
import time
from collections import OrderedDict
from typing import Literal, overload
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import aiohttp
from langbot_plugin.api.entities.builtin.platform import entities

from langbot.pkg.utils import httpclient

from . import directory

CLOUD_API = 'https://api.gwpad.com/v1'


class GWPadError(RuntimeError):
    """Safe to display without exposing response bodies or WebSocket tickets."""

    def __init__(self, message: str, *, gateway_code: str | None = None):
        super().__init__(message)
        self.gateway_code = gateway_code



class GWPadLoginBlocked(GWPadError):
    """Stop this connection until an operator fixes the account or credentials."""


class GWPadPending(GWPadError):
    """An expected login state. No transport reconnect is needed yet."""


def _connection_state(info: dict) -> str:
    """An open transport may outlive the WeChat login it previously served."""
    heartbeat = info.get('heartbeatStatus')
    if isinstance(heartbeat, dict):

        def counter(value):
            return value if type(value) is int and value >= 0 else 0

        failures = counter(heartbeat.get('consecutiveFailures'))
        success = counter(heartbeat.get('lastSuccessAt'))
        failure = counter(heartbeat.get('lastFailureAt'))
        login = counter(info.get('loginAt'))
        # Ignore failures from the previous account session and superseded failures.
        if failures and failure >= login and failure > success:
            if failures >= 2 and info.get('syncReady') is False and (not success or success < login):
                return 'offline'
            return 'uncertain'
    if info.get('syncReady') is False:
        return 'sync_pending'
    return 'online'


def login_state(result: dict) -> str:
    """GetLoginStatus communicates most offline states through non-2xx responses."""
    info = result.get('Data')
    info = info if isinstance(info, dict) else {}
    reason = result.get('CodeValue')
    if reason == 'ACCESS_TOKEN_ACCOUNT_CONFLICT':
        return 'conflict'
    if reason in (
        'ACCOUNT_SAFETY_HOLD',
        'WECHAT_ACCOUNT_RESTRICTED',
        'UPSTREAM_RISK_CONTROLLED',
    ):
        return 'protected'
    if reason in (
        'INVALID_CREDENTIAL',
        'CREDENTIAL_DISABLED',
        'CREDENTIAL_EXPIRED',
        'PERMISSION_DENIED',
        'CREDENTIAL_REVOKED',
        'ACCOUNT_NOT_FOUND',
    ):
        return 'credential'
    if reason in ('SESSION_NOT_BOUND', 'CLOUD_NODE_NOT_BOUND'):
        return 'unbound'
    if info.get('loginState') in ('offline', 'no_login', 'manual_logout') or info.get('sessionReady') is False:
        return 'offline'
    if reason == 'SESSION_INITIALIZING' or info.get('loginState') == 'initializing':
        return 'initializing'
    if reason in ('ACCOUNT_OFFLINE', 'SESSION_NOT_READY', 'MANUAL_LOGOUT'):
        return 'offline'
    if result.get('Success') is True:
        if info.get('online') is True and info.get('wxid'):
            return _connection_state(info)
        if info.get('online') is False:
            return 'offline'
    return 'unavailable'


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
            'EMOJI_GIF_INVALID',
            'EMOJI_GIF_BUDGET_EXCEEDED',
            'EMOJI_GIF_PROTOCOL_LENGTH_EXCEEDED',
            'EMOJI_SHORT_LINK_REJECTED',
            'EMOJI_TRANSPORT_FAILED',
            'EMOJI_RECEIPT_REJECTED',
        ):
            raise GWPadError(reason, gateway_code=reason)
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

        self.auto_silk = config.get('auto_silk', True) is True
        self.download_channels = config.get('download_channels', True) is True
        self._rooms: OrderedDict[str, tuple[float, dict[str, entities.UserGroupMember]]] = OrderedDict()
        self._send_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

        self._next_text: OrderedDict[str, float] = OrderedDict()

    async def send_payload(self, chat: str, path: str, body: dict) -> dict:
        # Called under send_lock. Some gateway builds derive the client
        # message ID from integer seconds. Space successive texts in this chat.
        if path not in ('/Msg/SendTxt', '/Msg/ShareLocation'):
            return await self.request(path, body)
        delay = self._next_text.get(chat, 0) - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            return await self.request(path, body)
        finally:
            self._next_text[chat] = time.monotonic() + 1.01
            self._next_text.move_to_end(chat)
            if len(self._next_text) > 256:
                self._next_text.popitem(last=False)

    def send_lock(self, chat: str) -> asyncio.Lock:
        return self._send_locks.setdefault(chat, asyncio.Lock())

    def cached_members(self, chat: str) -> dict[str, entities.UserGroupMember] | None:
        cached = self._rooms.get(chat)
        if cached and cached[0] > time.monotonic():
            self._rooms.move_to_end(chat)
            return cached[1]
        return None

    async def group_members(self, chat: str, *, refresh: bool = False) -> dict[str, entities.UserGroupMember]:
        cached = self.cached_members(chat)
        if cached is not None and not refresh:
            if not cached:
                raise GWPadError('GWPad group members temporarily unavailable')
            return cached
        try:
            data = await self.request('/Group/GetChatRoomMemberDetail', {'QID': chat})
            members = directory.members(data, chat)
            if not members:
                raise ValueError('Empty member response')
        except (GWPadError, ValueError) as exc:
            self._remember_room(chat, {})
            raise GWPadError('GWPad group members unavailable') from exc
        self._remember_room(chat, members)
        return members

    def _remember_room(self, chat: str, members: dict[str, entities.UserGroupMember]):
        self._rooms[chat] = (time.monotonic() + (900 if members else 30), members)
        self._rooms.move_to_end(chat)
        if len(self._rooms) > 32:
            self._rooms.popitem(last=False)

    async def group_member_names(self, chat: str) -> dict[str, str]:
        """Never let a failed name lookup prevent the native mention."""
        try:
            async with asyncio.timeout(2):
                members = await self.group_members(chat)
            return {uid: member.display_name or uid for uid, member in members.items()}
        except TimeoutError:
            self._remember_room(chat, {})
            return {}
        except GWPadError:
            return {}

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
                if path == '/Login/GetLoginStatus?autoLogin=false' and response.status in (
                    200,
                    400,
                    401,
                    403,
                    409,
                    502,
                ):
                    result = await httpclient.read_json_limited(response)
                    state = login_state(result) if isinstance(result, dict) else 'unavailable'
                    if state in ('protected', 'conflict'):
                        raise GWPadLoginBlocked(
                            'GWPad account protected or binding conflict. Review in GWPad before restarting.'
                        )
                    if state == 'credential' or response.status in (401, 403):
                        raise GWPadLoginBlocked(
                            'GWPad access denied. Check the saved account token and restart the bot.'
                        )
                    if state in ('unbound', 'initializing', 'offline', 'uncertain'):
                        raise GWPadPending(state)
                    if response.status == 200:
                        return unpack(result)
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
        if status.get('online') is not True or not status.get('wxid'):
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
        return base64.b64encode(await self.download_chunks(image, chat, video=False)).decode('ascii')

    async def download_chunks(self, media: dict, chat: str, *, video: bool) -> bytes:
        # Only the adapter selects the endpoint, never the received message.
        ctx = media.get('download_context')
        if not isinstance(ctx, dict) or ctx.get('to_wxid') != chat:
            raise GWPadError('Missing or mismatched GWPad download context')
        size = ctx.get('data_len')
        # Image download_context points at the HD variant when available.
        expected = (None if video else media.get('hd_data_len')) or media.get('data_len', size)
        if type(size) is not int or not 0 < size <= httpclient.DEFAULT_REMOTE_BODY_LIMIT or expected != size:
            raise GWPadError('Missing or oversized GWPad media')
        path = '/Tools/DownloadVideo' if video else '/Tools/DownloadImg'
        buf = bytearray()
        async with asyncio.timeout(60):
            for _ in range(512):
                length = min(65536, size - len(buf))
                result = await self.request(
                    path,
                    {
                        'msg_id': ctx['msg_id'],
                        'to_wxid': chat,
                        'data_len': size,
                        'compress_type': ctx.get('compress_type', 0),
                        'section': {'start_pos': len(buf), 'data_len': length},
                    },
                )
                base = result.get('BaseResponse') or result.get('baseResponse') or {}
                chunk = result.get('data')
                if (
                    not isinstance(base, dict)
                    or base.get('ret', 0) != 0
                    or not isinstance(chunk, dict)
                    or result.get('startPos', len(buf)) != len(buf)
                    or result.get('totalLen', size) != size
                    or str(result.get('msgId', ctx['msg_id'])) != str(ctx['msg_id'])
                ):
                    raise GWPadError('Inconsistent GWPad media response')
                part = base64.b64decode(chunk['buffer'], validate=True)
                if not 0 < len(part) <= length or chunk.get('iLen', len(part)) != len(part):
                    raise GWPadError('Invalid GWPad media chunk')
                buf.extend(part)
                if len(buf) == size:
                    return bytes(buf)
        raise GWPadError('Incomplete GWPad media')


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
