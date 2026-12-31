from __future__ import annotations

from langbot.pkg.i18n.adapters import adapter_t, localized_adapter

from langbot.pkg.platform.sources.lark import (
    LarkAdapter as LegacyLarkAdapter,
    NonBlockingLarkWSClient,
    bind_lark_runtime,
    connect_lark_ws,
)

import threading
import asyncio
from langbot.libs.webhook_tasks import WebhookTasks
import base64
import bisect
import hashlib
import hmac
import json
import re
import time
import traceback
import typing
import uuid

from Crypto.Cipher import AES
import lark_oapi
from lark_oapi.api.auth.v3 import (
    CreateAppAccessTokenRequest,
    CreateAppAccessTokenRequestBody,
    CreateAppAccessTokenResponse,
    CreateTenantAccessTokenRequest,
    CreateTenantAccessTokenRequestBody,
    CreateTenantAccessTokenResponse,
    ResendAppTicketRequest,
    ResendAppTicketRequestBody,
    ResendAppTicketResponse,
)
from lark_oapi.api.cardkit.v1 import (
    Card,
    ContentCardElementRequest,
    ContentCardElementRequestBody,
    ContentCardElementResponse,
    CreateCardRequest,
    CreateCardRequestBody,
    CreateCardResponse,
    UpdateCardRequest,
    UpdateCardRequestBody,
    UpdateCardResponse,
)
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    CreateMessageResponse,
    EventMessage,
    EventSender,
    GetChatRequest,
    GetMessageRequest,
    P2ImMessageReceiveV1,
    P2ImMessageReceiveV1Data,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
    ReplyMessageResponse,
)
import pydantic
import quart

from .stream_card import build_card, streaming_text

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger
from langbot.pkg.platform.adapters.lark.api_impl import LarkAPIMixin
from langbot.pkg.platform import lark_resource
from langbot.pkg.platform.adapters.lark.event_converter import LarkEventConverter
from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter
from langbot.pkg.platform.adapters.lark.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.adapters.lark.interaction import (
    acknowledge_interaction,
    interaction_delivery_capabilities,
    interaction_event_from_callback,
    interaction_event_from_webhook,
    send_interaction,
)
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError
from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionHandle,
    InteractionRequest,
    InteractionSubmission,
)


# Outbound Markdown table detection. Tables the frozen legacy check recognizes always use a
# card; the helpers below add the GFM forms it misses (alignment colons, optional outer pipes).
_CODE_FENCE_PATTERN = re.compile(r'(`{3,}(?=[^`]*$)|~{3,})(.*)')
_TABLE_DELIMITER_CELL_PATTERN = re.compile(r':?-+:?')
_UNESCAPED_PIPE_PATTERN = re.compile(r'(?<!\\)\|')
# Feishu renders at most four tables in one card Markdown component.
_MAX_CARD_MARKDOWN_TABLES = 4
# Feishu refuses a request body over 150 KB for a text and 30 KB for a post (error 230025).
# 2 KB of each are kept for the other request fields.
_MAX_TEXT_BYTES = 148 * 1024
_MAX_POST_BYTES = 28 * 1024


def _table_cells(line: str) -> list[str]:
    """Split a stripped table row into cells, ignoring optional outer pipes."""
    if '|' not in line:
        return []
    cells = [cell.strip() for cell in _UNESCAPED_PIPE_PATTERN.split(line)]
    if len(cells) > 1 and not cells[0]:
        cells = cells[1:]
    if len(cells) > 1 and not cells[-1]:
        cells = cells[:-1]
    return cells


def _count_gfm_tables(text: str) -> int:
    """Count header rows directly followed by a delimiter row of equal width, outside code fences."""
    count = 0
    fence = ''
    header: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = _CODE_FENCE_PATTERN.fullmatch(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ''
            continue
        if match:
            fence = match[1]
            header = []
            continue
        cells = _table_cells(line)
        if header and len(cells) == len(header) and all(map(_TABLE_DELIMITER_CELL_PATTERN.fullmatch, cells)):
            count += 1
            cells = []
        header = cells
    return count


def _card_markdown(text_elements: list[list[dict]]) -> str:
    """Render outbound elements as card Markdown, keeping mentions off the table rows."""
    paragraphs = []
    for paragraph in text_elements:
        text = ''
        previous_tag = None
        previous_has_table = False
        for ele in paragraph:
            tag = ele.get('tag')
            content = f'<at id={ele.get("user_id", "")}></at>' if tag == 'at' else ele.get('text', '')
            has_table = tag == 'md' and (
                LegacyLarkAdapter._has_markdown_table([[ele]]) or _count_gfm_tables(content) > 0
            )
            if (previous_tag == 'at' and has_table) or (previous_has_table and tag == 'at'):
                text += '\n\n'
            text += content
            previous_tag, previous_has_table = tag, has_table
        paragraphs.append(text)
    return '\n\n'.join(paragraphs)


def _request_size(content: typing.Any) -> int:
    """Count the bytes of content in the request body, which holds it as a JSON string inside JSON."""
    return len(json.dumps(json.dumps(content, ensure_ascii=False), ensure_ascii=False).encode('utf-8'))


def _cut_text(text: str, limit: int) -> tuple[str, str]:
    """Cut off the longest start of text that fits the limit, up to a line break if there is one nearby."""
    lengths = range(1, min(len(text), limit) + 1)
    cut = bisect.bisect_right(lengths, limit, key=lambda length: _request_size(text[:length]))
    if cut < len(text):
        cut = text.rfind('\n', cut // 2, cut) + 1 or max(cut, 1)
    return text[:cut], text[cut:]


def _split_text(text: str) -> list[str]:
    parts = []
    while text:
        part, text = _cut_text(text, _MAX_TEXT_BYTES)
        parts.append(part)
    return parts or [text]


def _split_post(text_elements: list[list[dict]]) -> list[list[list[dict]]]:
    """Share the paragraphs out over posts that fit the limit, cutting only a text that is too long."""
    if _request_size(text_elements) <= _MAX_POST_BYTES:
        return [text_elements]
    posts: list[list[list[dict]]] = [[]]
    room = _MAX_POST_BYTES
    for paragraph in text_elements:
        row: list[dict] = []
        posts[-1].append(row)
        pending = paragraph[::-1]
        while pending:
            ele = pending.pop()
            if _request_size([[ele]]) > room and room < _MAX_POST_BYTES // 2:
                if not row:
                    posts[-1].pop()
                row = []
                posts.append([row])
                room = _MAX_POST_BYTES
            if _request_size([[ele]]) > room:
                text, rest = _cut_text(ele['text'], room - _request_size([[{**ele, 'text': ''}]]))
                pending.append({**ele, 'text': rest})
                ele = {**ele, 'text': text}
            row.append(ele)
            room -= _request_size([[ele]])
    return posts


class AESCipher:
    def __init__(self, key: str):
        self.key = hashlib.sha256(self.str_to_bytes(key)).digest()

    @staticmethod
    def str_to_bytes(data):
        if isinstance(data, str):
            return data.encode('utf8')
        return data

    @staticmethod
    def _unpad(value: bytes) -> bytes:
        return value[: -value[len(value) - 1]]

    def decrypt_string(self, encrypted: str) -> str:
        encrypted_bytes = base64.b64decode(encrypted)
        iv = encrypted_bytes[: AES.block_size]
        cipher = AES.new(self.key, AES.MODE_CBC, iv)
        return self._unpad(cipher.decrypt(encrypted_bytes[AES.block_size :])).decode('utf8')


async def _cancel_ws_cache_task(client: typing.Any) -> None:
    """Stop the Lark SDK cache cron, which has no public shutdown API."""
    cache_task = getattr(getattr(client, '_cache', None), '_cron', None)
    if not isinstance(cache_task, asyncio.Task):
        return
    cache_task.cancel()
    if cache_task.get_loop() is asyncio.get_running_loop():
        await asyncio.gather(cache_task, return_exceptions=True)


class LarkAdapter(LarkAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    bot: lark_oapi.ws.Client = pydantic.Field(exclude=True)
    api_client: lark_oapi.Client = pydantic.Field(exclude=True)
    quart_app: quart.Quart = pydantic.Field(exclude=True)
    cipher: AESCipher = pydantic.Field(exclude=True)

    _webhook_tasks: WebhookTasks = pydantic.PrivateAttr(default_factory=WebhookTasks)
    inbound_event_tasks: set[asyncio.Task] = pydantic.Field(default_factory=set, exclude=True)
    threadsafe_event_futures: set[typing.Any] = pydantic.Field(default_factory=set, exclude=True)
    threadsafe_event_lock: typing.Any = pydantic.Field(default_factory=threading.Lock, exclude=True)
    _MAX_INBOUND_EVENTS: typing.ClassVar[int] = 100
    _MAX_MESSAGE_CACHE_SIZE: typing.ClassVar[int] = 512
    _MAX_METADATA_CACHE_SIZE: typing.ClassVar[int] = 2048
    config: dict
    lark_tenant_key: str = pydantic.Field(exclude=True, default='')
    app_ticket: str | None = None
    app_access_token: str | None = None
    app_access_token_expire_at: int | None = None
    tenant_access_tokens: dict[str, dict[str, typing.Any]] = pydantic.Field(default_factory=dict)
    bot_uuid: str | None = None
    event_loop: asyncio.AbstractEventLoop | None = pydantic.Field(exclude=True, default=None)

    message_converter: LarkMessageConverter = LarkMessageConverter()
    event_converter: LarkEventConverter = LarkEventConverter()
    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = pydantic.Field(default_factory=dict)
    card_id_dict: dict[str, str] = pydantic.Field(default_factory=dict)
    card_sequence_dict: dict[str, int] = pydantic.Field(default_factory=dict)
    card_last_update_dict: dict[str, float] = pydantic.Field(default_factory=dict)
    closed_streaming_cards: set[str] = pydantic.Field(default_factory=set)
    pending_monitoring_msg: dict[str, str] = pydantic.Field(default_factory=dict)
    reply_to_monitoring_msg: dict[str, tuple[str, float]] = pydantic.Field(default_factory=dict)
    _message_cache: dict[str, platform_events.MessageReceivedEvent] = pydantic.PrivateAttr(default_factory=dict)
    _user_cache: dict[str, platform_entities.User] = pydantic.PrivateAttr(default_factory=dict)
    _group_cache: dict[str, platform_entities.UserGroup] = pydantic.PrivateAttr(default_factory=dict)
    _bot_open_ids: dict[str, str] = pydantic.PrivateAttr(default_factory=dict)
    _bot_identity_lock: asyncio.Lock = pydantic.PrivateAttr(default_factory=asyncio.Lock)
    _monitoring_mapping_ttl: int = 600

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger, **kwargs):
        required_keys = ['app_id', 'app_secret']
        missing_keys = [key for key in required_keys if not config.get(key)]
        if missing_keys:
            raise ValueError(f'Lark missing required config: {", ".join(missing_keys)}')

        api_client = self.build_api_client(config)
        event_handler = self._build_event_handler()
        bot = NonBlockingLarkWSClient(
            config['app_id'],
            config['app_secret'],
            event_handler=event_handler,
            domain=LegacyLarkAdapter._resolve_domain(config),
        )
        cipher = AESCipher(config.get('encrypt-key', ''))

        super().__init__(
            config=config,
            logger=logger,
            lark_tenant_key=config.get('lark_tenant_key', ''),
            bot_account_id=config['app_id'],
            bot=bot,
            api_client=api_client,
            quart_app=quart.Quart(__name__),
            cipher=cipher,
            listeners={},
            card_id_dict={},
            card_sequence_dict={},
            card_last_update_dict={},
            closed_streaming_cards=set(),
            pending_monitoring_msg={},
            reply_to_monitoring_msg={},
            event_loop=None,
            **kwargs,
        )
        self._message_cache = {}
        self._user_cache = {}
        self._group_cache = {}
        self.request_app_ticket()

    def _build_event_handler(self):
        async def on_message(event: lark_oapi.im.v1.P2ImMessageReceiveV1):
            await self._handle_message_event(event)

        def sync_on_message(event: lark_oapi.im.v1.P2ImMessageReceiveV1):
            self._submit_coro(on_message(event))

        def sync_on_card_action(event):
            return self._handle_card_action_sync(event)

        def sync_on_bot_added(event):
            self._submit_coro(self._handle_bot_added_event(event))

        def sync_on_standard_event(event):
            self._submit_coro(self._handle_standard_event(json.loads(lark_oapi.JSON.marshal(event))))

        builder = (
            lark_oapi.EventDispatcherHandler.builder('', '')
            .register_p2_im_message_receive_v1(sync_on_message)
            .register_p2_im_chat_member_bot_added_v1(sync_on_bot_added)
            .register_p2_card_action_trigger(sync_on_card_action)
        )
        for registration in LarkEventConverter.STANDARD_EVENT_CALLBACKS.values():
            getattr(builder, registration)(sync_on_standard_event)
        return builder.build()

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'bot.invited_to_group',
            'bot.removed_from_group',
            'group.member_joined',
            'group.member_left',
            'group.info_updated',
            'message.deleted',
            'message.reaction',
            'platform.specific',
            'interaction.callback',
        ]

    def get_supported_apis(self) -> list[str]:
        return [
            'send_message',
            'reply_message',
            'get_message',
            'get_group_info',
            'get_group_member_info',
            'get_user_info',
            'get_file_url',
            'call_platform_api',
            'send_interaction',
            'update_interaction',
            'get_interaction_capabilities',
        ]

    def get_interaction_capabilities(self) -> dict[str, typing.Any]:
        return interaction_delivery_capabilities()

    async def send_interaction(
        self,
        target_type: str,
        target_id: str,
        request: InteractionRequest,
        callback_token: str,
        reply_to: str | None = None,
    ) -> InteractionHandle:
        result = await send_interaction(
            self,
            {
                'request': request.model_dump(mode='json'),
                'callback_token': callback_token,
                'reply_target': {'target_type': target_type, 'target_id': target_id, 'message_id': reply_to},
            },
        )
        handle = InteractionHandle.model_validate(result)
        handle.context['request'] = request.model_dump(mode='json')
        return handle

    async def update_interaction(
        self,
        handle: InteractionHandle,
        state: str,
        submission: InteractionSubmission | None = None,
    ) -> InteractionHandle:
        result = await acknowledge_interaction(
            self,
            {
                'update_target': handle.model_dump(mode='json'),
                'request': handle.context['request'],
                'submission': submission.model_dump(mode='json') if submission else {},
                'state': state,
            },
        )
        updated = InteractionHandle.model_validate(result)
        updated.context.update(handle.context)
        return updated

    @staticmethod
    def _plain_message(text: str) -> platform_message.MessageChain:
        return platform_message.MessageChain([platform_message.Plain(text=text)])

    def build_api_client(self, config: dict) -> lark_oapi.Client:
        builder = (
            lark_oapi.Client.builder()
            .app_id(config['app_id'])
            .app_secret(config['app_secret'])
            .domain(LegacyLarkAdapter._resolve_domain(config))
        )
        if config.get('app_type', 'self') == 'isv':
            builder = builder.app_type(lark_oapi.AppType.ISV)
        return builder.build()

    def request_app_ticket(self):
        if self.config.get('app_type', 'self') != 'isv':
            return
        request = (
            ResendAppTicketRequest.builder()
            .request_body(
                ResendAppTicketRequestBody.builder()
                .app_id(self.config['app_id'])
                .app_secret(self.config['app_secret'])
                .build()
            )
            .build()
        )
        response: ResendAppTicketResponse = self.api_client.auth.v3.app_ticket.resend(request)
        if not response.success():
            raise RuntimeError(f'Lark app_ticket resend failed: {response.code} {response.msg}')

    def request_app_access_token(self):
        if self.config.get('app_type', 'self') != 'isv':
            return
        request = (
            CreateAppAccessTokenRequest.builder()
            .request_body(
                CreateAppAccessTokenRequestBody.builder()
                .app_id(self.config['app_id'])
                .app_secret(self.config['app_secret'])
                .app_ticket(self.app_ticket)
                .build()
            )
            .build()
        )
        response: CreateAppAccessTokenResponse = self.api_client.auth.v3.app_access_token.create(request)
        if not response.success():
            raise RuntimeError(f'Lark app_access_token failed: {response.code} {response.msg}')
        content = json.loads(response.raw.content)
        self.app_access_token = content['app_access_token']
        self.app_access_token_expire_at = int(time.time()) + content['expire'] - 300

    def get_app_access_token(self):
        if self.config.get('app_type', 'self') != 'isv':
            return None
        if (
            self.app_access_token is None
            or self.app_access_token_expire_at is None
            or int(time.time()) >= self.app_access_token_expire_at
        ):
            self.request_app_access_token()
        return self.app_access_token

    def request_tenant_access_token(self, tenant_key: str):
        if self.config.get('app_type', 'self') != 'isv':
            return
        request = (
            CreateTenantAccessTokenRequest.builder()
            .request_body(
                CreateTenantAccessTokenRequestBody.builder()
                .app_access_token(self.get_app_access_token())
                .tenant_key(tenant_key)
                .build()
            )
            .build()
        )
        response: CreateTenantAccessTokenResponse = self.api_client.auth.v3.tenant_access_token.create(request)
        if not response.success():
            raise RuntimeError(f'Lark tenant_access_token failed: {response.code} {response.msg}')
        content = json.loads(response.raw.content)
        self.tenant_access_tokens[tenant_key] = {
            'token': content['tenant_access_token'],
            'expire_at': int(time.time()) + content['expire'] - 300,
        }
        now = int(time.time())
        for key, token in tuple(self.tenant_access_tokens.items()):
            if int(token.get('expire_at', 0)) <= now:
                self.tenant_access_tokens.pop(key, None)
        while len(self.tenant_access_tokens) > 1024:
            self.tenant_access_tokens.pop(next(iter(self.tenant_access_tokens)), None)

    def get_tenant_access_token(self, tenant_key: str | None):
        if self.config.get('app_type', 'self') != 'isv' or not tenant_key:
            return None
        cached = self.tenant_access_tokens.get(tenant_key)
        if cached is None or int(time.time()) >= cached['expire_at']:
            self.request_tenant_access_token(tenant_key)
        return self.tenant_access_tokens.get(tenant_key, {}).get('token')

    @localized_adapter
    async def send_message(
        self,
        target_type: str,
        target_id: str,
        message: platform_message.MessageChain,
    ) -> platform_events.MessageResult:
        text_elements, media_items = await self.message_converter.yiri2target(message, self.api_client)
        receive_id_type = 'chat_id' if target_type == 'group' else 'open_id'
        message_ids: list[str] = []

        for msg_type, content in self._outbound_payloads(text_elements, media_items):
            request = (
                CreateMessageRequest.builder()
                .receive_id_type(receive_id_type)
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(str(target_id))
                    .content(json.dumps(content, ensure_ascii=False))
                    .msg_type(msg_type)
                    .uuid(str(uuid.uuid4()))
                    .build()
                )
                .build()
            )
            response: CreateMessageResponse = await self.api_client.im.v1.message.acreate(request)
            if not response.success():
                raise RuntimeError(f'Lark send_message failed: {response.code} {response.msg}')
            message_ids.append(getattr(response.data, 'message_id', ''))

        return platform_events.MessageResult(
            message_id=message_ids[-1] if message_ids else '', raw={'message_ids': message_ids}
        )

    @localized_adapter
    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ) -> platform_events.MessageResult:
        text_elements, media_items = await self.message_converter.yiri2target(message, self.api_client)
        tenant_key = self._tenant_key_from_source(message_source)
        message_ids: list[str] = []
        state = self._reply_stream_state(message_source)
        # An interruption before the first model chunk must finish the progress card.
        if await self.is_stream_output_supported() and text_elements and not media_items:
            async with state['lock']:
                stream_id = state.get('message_id')
                if state.get('progress_only') and stream_id in self.card_id_dict and not state['finished']:
                    content = self._stream_text(text_elements)
                    await self._update_streaming_card(
                        stream_id, content, is_final=True, msg_sequence=1, tenant_key=tenant_key
                    )
                    state['finished'] = True
                    return platform_events.MessageResult(message_id=state.get('reply_message_id', ''))

        for msg_type, content in self._outbound_payloads(text_elements, media_items):
            request = (
                ReplyMessageRequest.builder()
                .message_id(self._message_id_from_source(message_source))
                .request_body(
                    ReplyMessageRequestBody.builder()
                    .content(json.dumps(content, ensure_ascii=False))
                    .msg_type(msg_type)
                    .reply_in_thread(False)
                    .uuid(str(uuid.uuid4()))
                    .build()
                )
                .build()
            )
            response: ReplyMessageResponse = await self.api_client.im.v1.message.areply(
                request, self.request_option(tenant_key)
            )
            if not response.success():
                raise RuntimeError(f'Lark reply_message failed: {response.code} {response.msg}')
            message_ids.append(getattr(response.data, 'message_id', ''))

        return platform_events.MessageResult(
            message_id=message_ids[-1] if message_ids else '', raw={'message_ids': message_ids}
        )

    def _outbound_payloads(self, text_elements: list[list[dict]], media_items: list[dict]) -> list[tuple[str, dict]]:
        payloads: list[tuple[str, dict]] = []
        if text_elements:
            needs_post = any(ele.get('tag') == 'at' for paragraph in text_elements for ele in paragraph)
            card_text = _card_markdown(text_elements)
            # Paragraphs are split on blank lines, so scan the joined text to see whole code fences.
            if (
                LegacyLarkAdapter._has_markdown_table(text_elements)
                or 0 < _count_gfm_tables(card_text) <= _MAX_CARD_MARKDOWN_TABLES
            ):
                payloads.append(
                    (
                        'interactive',
                        {
                            'schema': '2.0',
                            'config': {'wide_screen_mode': True},
                            'body': {'elements': [{'tag': 'markdown', 'content': card_text}]},
                        },
                    )
                )
            elif needs_post:
                for content in _split_post(text_elements):
                    payloads.append(('post', {'zh_Hans': {'title': '', 'content': content}}))
            else:
                parts = []
                for paragraph in text_elements:
                    text = ''.join(ele.get('text', '') for ele in paragraph)
                    if text:
                        parts.append(text)
                for text in _split_text('\n\n'.join(parts)):
                    payloads.append(('text', {'text': text}))
        for media in media_items:
            payloads.append((media['msg_type'], media['content']))
        return payloads

    async def is_stream_output_supported(self) -> bool:
        return bool(self.config.get('enable-stream-reply', False))

    async def on_monitoring_message_created(self, query, monitoring_message_id: str):
        user_msg_id = getattr(query.message_event, 'message_id', None)
        if not user_msg_id:
            user_msg_id = getattr(getattr(query.message_event, 'message_chain', None), 'message_id', None)
        if user_msg_id:
            self.pending_monitoring_msg[str(user_msg_id)] = monitoring_message_id
            while len(self.pending_monitoring_msg) > 1000:
                self.pending_monitoring_msg.pop(next(iter(self.pending_monitoring_msg)), None)

    @staticmethod
    def _reply_stream_state(event) -> dict:
        """Keep one lock and current reply on the inbound event, bounded by its lifetime."""
        state = getattr(event, '_lark_reply_stream', None)
        if state is None:
            state = {'lock': asyncio.Lock(), 'finished': False, 'progress_only': False, 'progress_failed': False}
            object.__setattr__(event, '_lark_reply_stream', state)
        return state

    @staticmethod
    def _stream_text(text_elements) -> str:
        return '\n\n'.join(
            ''.join(ele.get('text', '') for ele in paragraph if ele.get('tag') in {'text', 'md'})
            for paragraph in text_elements
        )

    @localized_adapter
    async def reply_progress(self, message_source, message, quote_origin=False):
        if not await self.is_stream_output_supported():
            return await self.reply_message(message_source, message, quote_origin=quote_origin)
        state = self._reply_stream_state(message_source)
        async with state['lock']:
            if state['finished'] or state['progress_failed']:
                return
            try:
                stream_id = state.get('message_id')
                if stream_id not in self.card_id_dict:
                    stream_id = f'activity:{uuid.uuid4()}'
                    await self._create_reply_card(stream_id, message_source, state)
                    state['progress_only'] = True
                text_elements, _ = await self.message_converter.yiri2target(message, self.api_client)
                await self._update_streaming_card(
                    stream_id,
                    self._stream_text(text_elements),
                    is_final=False,
                    msg_sequence=1,
                    tenant_key=self._tenant_key_from_source(message_source),
                    force=True,
                )
            except BaseException:
                # Optional progress must not repeatedly retry failed creation or block the answer.
                state['progress_failed'] = True
                raise

    async def create_message_card(self, message_id, event) -> bool:
        state = self._reply_stream_state(event)
        async with state['lock']:
            return await self._create_reply_card(str(message_id), event, state)

    async def _create_reply_card(self, message_id: str, event, state: dict) -> bool:
        previous_id = state.get('message_id')
        if (
            previous_id in self.card_id_dict
            and not state['finished']
            and (state['progress_only'] or previous_id == message_id)
        ):
            if previous_id != message_id:
                self.card_id_dict[message_id] = self.card_id_dict.pop(previous_id)
            state.update(message_id=message_id, progress_only=False)
            return True
        card_id = await self.create_card_id(message_id, tenant_key=self._tenant_key_from_source(event))
        content = {'type': 'card', 'data': {'card_id': card_id, 'template_variable': {'content': 'Thinking...'}}}
        request = (
            ReplyMessageRequest.builder()
            .message_id(self._message_id_from_source(event))
            .request_body(
                ReplyMessageRequestBody.builder().content(json.dumps(content)).msg_type('interactive').build()
            )
            .build()
        )
        try:
            response: ReplyMessageResponse = await self.api_client.im.v1.message.areply(
                request, self.request_option(self._tenant_key_from_source(event))
            )
            if not response.success():
                raise RuntimeError(f'Lark create_message_card failed: {response.code} {response.msg}')
        except BaseException:
            self.card_id_dict.pop(message_id, None)
            self.card_sequence_dict.pop(card_id, None)
            self.card_last_update_dict.pop(card_id, None)
            self.closed_streaming_cards.discard(card_id)
            raise
        state.update(
            message_id=message_id,
            reply_message_id=getattr(response.data, 'message_id', ''),
            finished=False,
            progress_only=False,
            progress_failed=False,
        )
        user_msg_id = self._message_id_from_source(event)
        reply_msg_id = getattr(response.data, 'message_id', None)
        monitoring_msg_id = self.pending_monitoring_msg.pop(str(user_msg_id), None)
        if reply_msg_id and monitoring_msg_id:
            self.reply_to_monitoring_msg[reply_msg_id] = (monitoring_msg_id, time.time())
        now = time.time()
        for key, (_, timestamp) in tuple(self.reply_to_monitoring_msg.items()):
            if now - timestamp > self._monitoring_mapping_ttl:
                self.reply_to_monitoring_msg.pop(key, None)
        while len(self.reply_to_monitoring_msg) > 1000:
            self.reply_to_monitoring_msg.pop(next(iter(self.reply_to_monitoring_msg)), None)
        return True

    async def create_message_card_for_target(self, message_id: str, target_type: str, target_id: str) -> bool:
        if target_type not in {'group', 'person'} or not target_id:
            raise ValueError('Lark streaming card requires a group or person target')
        card_id = await self.create_card_id(message_id)
        content = {'type': 'card', 'data': {'card_id': card_id, 'template_variable': {'content': 'Thinking...'}}}
        request = (
            CreateMessageRequest.builder()
            .receive_id_type('chat_id' if target_type == 'group' else 'open_id')
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(target_id)
                .content(json.dumps(content))
                .msg_type('interactive')
                .uuid(str(uuid.uuid4()))
                .build()
            )
            .build()
        )
        response: CreateMessageResponse = await self.api_client.im.v1.message.acreate(request)
        if not response.success():
            self.card_id_dict.pop(message_id, None)
            self.card_sequence_dict.pop(card_id, None)
            raise RuntimeError(f'Lark create_message_card_for_target failed: {response.code} {response.msg}')
        return True

    async def create_card_id(self, message_id, *, tenant_key: str | None = None) -> str:
        while len(self.card_id_dict) >= 1000:
            old_key = next(iter(self.card_id_dict))
            old_card = self.card_id_dict.pop(old_key)
            self.card_sequence_dict.pop(old_card, None)
            self.card_last_update_dict.pop(old_card, None)
            self.closed_streaming_cards.discard(old_card)
        card_data = build_card(streaming=True)
        request = (
            CreateCardRequest.builder()
            .request_body(CreateCardRequestBody.builder().type('card_json').data(json.dumps(card_data)).build())
            .build()
        )
        response: CreateCardResponse = await self.api_client.cardkit.v1.card.acreate(
            request, self.request_option(tenant_key)
        )
        if not response.success():
            raise RuntimeError(f'Lark create_card failed: {response.code} {response.msg}')
        card_id = str(response.data.card_id)
        self.card_id_dict[str(message_id)] = card_id
        self.card_sequence_dict[card_id] = 0
        self.card_last_update_dict.pop(card_id, None)
        self.closed_streaming_cards.discard(card_id)
        return card_id

    def _next_card_sequence(self, card_id: str) -> int:
        current = self.card_sequence_dict.get(card_id, 0)
        sequence = current + 1
        self.card_sequence_dict[card_id] = sequence
        return sequence

    @staticmethod
    def _streaming_mode_closed(response: ContentCardElementResponse) -> bool:
        return response.code == 300309 or 'streaming mode is closed' in str(response.msg).lower()

    async def _replace_streaming_card(
        self, card_id: str, content: str, *, finished: bool = True, tenant_key: str | None = None
    ) -> None:
        sequence = self._next_card_sequence(card_id)
        card_data = build_card(content, finished=finished)
        request = (
            UpdateCardRequest.builder()
            .card_id(card_id)
            .request_body(
                UpdateCardRequestBody.builder()
                .sequence(sequence)
                .uuid(str(uuid.uuid4()))
                .card(Card.builder().type('card_json').data(json.dumps(card_data, ensure_ascii=False)).build())
                .build()
            )
            .build()
        )
        response: UpdateCardResponse = await self.api_client.cardkit.v1.card.aupdate(
            request, self.request_option(tenant_key)
        )
        if not response.success():
            raise RuntimeError(f'Lark card update failed: {response.code} {response.msg}')
        self.closed_streaming_cards.add(card_id)

    @localized_adapter
    async def reply_message_chunk(
        self,
        message_source: platform_events.MessageEvent,
        bot_message,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
        is_final: bool = False,
    ):
        cumulative_content = getattr(bot_message, 'all_content', None)
        if isinstance(cumulative_content, str) and cumulative_content:
            content = cumulative_content
        else:
            text_elements, _ = await self.message_converter.yiri2target(message, self.api_client)
            content = self._stream_text(text_elements)
        state = self._reply_stream_state(message_source)
        async with state['lock']:
            await self._update_streaming_card(
                bot_message.resp_message_id,
                content,
                is_final=is_final,
                tool_calls=bot_message.tool_calls,
                msg_sequence=bot_message.msg_sequence,
                tenant_key=self._tenant_key_from_source(message_source),
            )
            if is_final and not bot_message.tool_calls and state.get('message_id') == bot_message.resp_message_id:
                state['finished'] = True

    async def reply_message_chunk_for_target(self, *, message_id: str, content: str, is_final: bool) -> None:
        await self._update_streaming_card(message_id, content, is_final=is_final, msg_sequence=1)

    async def _update_streaming_card(
        self,
        message_id: str,
        content: str,
        *,
        is_final: bool,
        msg_sequence: int,
        tool_calls: typing.Any = None,
        tenant_key: str | None = None,
        force: bool = False,
    ) -> None:
        card_id = self.card_id_dict[message_id]
        has_sent_update = self.card_sequence_dict.get(card_id, 0) > 0
        now = time.monotonic()
        last_update = self.card_last_update_dict.get(card_id, 0.0)
        is_high_frequency_chunk = now - last_update < 1.0
        if has_sent_update and is_high_frequency_chunk and msg_sequence % 8 != 0 and not is_final and not force:
            return
        if (is_final and not tool_calls) or card_id in self.closed_streaming_cards:
            await self._replace_streaming_card(
                card_id, content, finished=is_final and not tool_calls, tenant_key=tenant_key
            )
        else:
            sequence = self._next_card_sequence(card_id)
            request = (
                ContentCardElementRequest.builder()
                .card_id(card_id)
                .element_id('streaming_txt')
                .request_body(
                    ContentCardElementRequestBody.builder().content(streaming_text(content)).sequence(sequence).build()
                )
                .build()
            )
            response: ContentCardElementResponse = await self.api_client.cardkit.v1.card_element.acontent(
                request, self.request_option(tenant_key)
            )
            if not response.success():
                if self._streaming_mode_closed(response):
                    await self._replace_streaming_card(
                        card_id, content, finished=is_final and not tool_calls, tenant_key=tenant_key
                    )
                else:
                    raise RuntimeError(f'Lark card_element update failed: {response.code} {response.msg}')
        self.card_last_update_dict[card_id] = now
        if is_final and not tool_calls:
            self.card_id_dict.pop(message_id, None)
            self.card_sequence_dict.pop(card_id, None)
            self.card_last_update_dict.pop(card_id, None)
            self.closed_streaming_cards.discard(card_id)

    @localized_adapter
    async def call_platform_api(self, action: str, params: dict = {}) -> dict:
        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            raise NotSupportedError(f'call_platform_api:{action}')
        return await handler(self, params)

    def register_listener(
        self,
        event_type: typing.Type[platform_events.Event],
        callback: typing.Callable[
            [platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None
        ],
    ):
        self.listeners[event_type] = callback

    def unregister_listener(
        self,
        event_type: typing.Type[platform_events.Event],
        callback: typing.Callable[
            [platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None
        ],
    ):
        if self.listeners.get(event_type) is callback:
            self.listeners.pop(event_type, None)

    def set_bot_uuid(self, bot_uuid: str):
        self.bot_uuid = bot_uuid

    async def open_file_stream(self, file_id: str) -> typing.AsyncGenerator[bytes, None]:
        """Stream an inbound file that was deferred when its message arrived."""
        resource = lark_resource.LarkResource.decode(file_id)
        if resource is None:
            raise lark_resource.LarkResourceError('unknown file')
        token = None
        if self.config.get('app_type', 'self') == 'isv':
            token = await asyncio.to_thread(self.get_tenant_access_token, resource.tenant_key)
        async for chunk in lark_resource.stream_resource(self.api_client, resource, tenant_token=token):
            yield chunk

    def get_launcher_id(self, event: platform_events.MessageEvent) -> str | None:
        source_event = getattr(event.source_platform_object, 'event', None)
        message = getattr(source_event, 'message', None) if source_event else None
        thread_id = getattr(message, 'thread_id', None)
        # Core keys sessions with the legacy event; both forms carry the group.
        if thread_id and isinstance(event, (platform_events.MessageReceivedEvent, platform_events.GroupMessage)):
            if event.group:
                return f'{event.group.id}_{thread_id}'
        return None

    def _verify_webhook_signature(self, request, raw_body: bytes) -> bool:
        """Verify the Lark/Feishu event-subscription callback signature.

        Per Lark's own event-security-verification protocol, a callback is
        authentic only if its ``X-Lark-Signature`` header equals
        sha256(timestamp + nonce + encrypt_key + body). Without this check
        any caller who reaches this webhook path can inject fabricated
        events (spoofed messages, card actions) regardless of whether they
        hold the app's Encrypt Key.
        """
        encrypt_key = self.config.get('encrypt-key', '') or ''
        if not encrypt_key:
            return False
        timestamp = request.headers.get('X-Lark-Request-Timestamp', '')
        nonce = request.headers.get('X-Lark-Request-Nonce', '')
        signature = request.headers.get('X-Lark-Signature', '')
        if not timestamp or not nonce or not signature:
            return False
        expected = hashlib.sha256((timestamp + nonce + encrypt_key).encode('utf-8') + raw_body).hexdigest()
        return hmac.compare_digest(expected, signature)

    def _verify_webhook_token(self, data) -> bool:
        """Authenticate plaintext callbacks when encryption is not configured."""
        expected = self.config.get('verification-token', '')
        if not isinstance(expected, str) or not expected or not isinstance(data, dict) or 'encrypt' in data:
            return False
        if data.get('schema') == '2.0':
            header = data.get('header')
            token = header.get('token') if isinstance(header, dict) else None
        else:
            token = data.get('token')
        return isinstance(token, str) and hmac.compare_digest(expected.encode('utf-8'), token.encode('utf-8'))

    @localized_adapter
    async def handle_unified_webhook(self, bot_uuid: str, path: str, request):
        try:
            raw_body = await request.get_data()
            encrypted_mode = bool(self.config.get('encrypt-key'))
            if encrypted_mode and not self._verify_webhook_signature(request, raw_body):
                await self.logger.error('Lark webhook signature verification failed, rejecting callback')
                return {'code': 403, 'message': 'signature verification failed'}, 403
            try:
                data = json.loads(raw_body)
            except (ValueError, UnicodeDecodeError):
                return {'code': 400, 'message': 'invalid JSON body'}, 400
            if not isinstance(data, dict):
                return {'code': 400, 'message': 'invalid callback body'}, 400
            if not encrypted_mode and not self._verify_webhook_token(data):
                await self.logger.error('Lark webhook token verification failed, rejecting callback')
                return {'code': 403, 'message': 'token verification failed'}, 403
            if 'encrypt' in data:
                data = json.loads(self.cipher.decrypt_string(data['encrypt']))
            event_type = self.get_event_type(data)
            if event_type == 'url_verification':
                return {'challenge': data.get('challenge')}
            if event_type == 'app_ticket':
                self.app_ticket = self._webhook_event(data).get('app_ticket')
                return {'code': 200, 'message': 'ok'}
            if event_type in LarkEventConverter.STANDARD_EVENT_CALLBACKS:
                await self._handle_standard_event(data)
                return {'code': 200, 'message': 'ok'}
            if event_type == 'im.message.receive_v1':
                p2v1 = P2ImMessageReceiveV1()
                p2v1.header = self._webhook_header(data)
                event_data = P2ImMessageReceiveV1Data()
                raw_event = self._webhook_event(data)
                event_data.message = EventMessage(raw_event['message'])
                event_data.sender = EventSender(raw_event['sender'])
                p2v1.event = event_data
                p2v1.schema = data.get('schema', '2.0')
                if not self._webhook_tasks.submit(self._handle_message_event, p2v1, self.logger):
                    return {'code': 503, 'message': 'webhook capacity reached'}, 503
                return {'code': 200, 'message': 'ok'}
            if event_type == 'im.chat.member.bot.added_v1':
                await self._handle_bot_added_event(lark_oapi.im.v1.P2ImChatMemberBotAddedV1(data))
                return {'code': 200, 'message': 'ok'}
            if event_type == 'card.action.trigger':
                interaction_event = interaction_event_from_webhook(data)
                if interaction_event is not None:
                    await self._dispatch_eba_event(interaction_event)
                    return self._interaction_action_response(interaction_event)
                feedback_event = self._feedback_event_from_webhook(data)
                if feedback_event and platform_events.FeedbackEvent in self.listeners:
                    await self.listeners[platform_events.FeedbackEvent](feedback_event, self)
                return {'toast': {'type': 'success', 'content': adapter_t(self, 'Thank you for your feedback')}}
            await self._dispatch_eba_event(LarkEventConverter.platform_specific(data, event_type, data))
            return {'code': 200, 'message': 'ok'}
        except Exception:
            await self.logger.error(f'Error in lark webhook: {traceback.format_exc()}')
            return {'code': 500, 'message': 'error'}

    def get_event_type(self, data: dict) -> str:
        schema = data.get('schema', '1.0')
        if schema == '2.0':
            return data.get('header', {}).get('event_type', '')
        if 'event' in data:
            return data['event'].get('type', '')
        return data.get('type', '')

    def _webhook_event(self, data: dict) -> dict:
        return data.get('event', {})

    def _webhook_header(self, data: dict):
        return type('LarkWebhookHeader', (), data.get('header', {}))()

    @property
    def startup_returns_when_connected(self) -> bool:
        return not self.config.get('enable-webhook', False)

    def bind_runtime(self, runtime):
        bind_lark_runtime(self, runtime)

    async def run_async(self):
        self.event_loop = asyncio.get_running_loop()
        if self.config.get('app_type', 'self') != 'isv':
            try:
                await self._get_bot_open_id(None)
            except Exception as exc:
                await self.logger.warning(f'Lark bot identity lookup failed; will retry on incoming message: {exc}')
        if not self.config.get('enable-webhook', False):
            await connect_lark_ws(self.bot)
        else:
            while True:
                await asyncio.sleep(1)

    async def kill(self) -> bool:
        await self._webhook_tasks.close()
        with self.threadsafe_event_lock:
            futures = list(self.threadsafe_event_futures)
        for future in futures:
            future.cancel()
        tasks = list(self.inbound_event_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.inbound_event_tasks.clear()
        self.pending_monitoring_msg.clear()
        self.reply_to_monitoring_msg.clear()
        self.tenant_access_tokens.clear()
        self.card_id_dict.clear()
        self.card_sequence_dict.clear()
        self.card_last_update_dict.clear()
        self.closed_streaming_cards.clear()
        self.bot._auto_reconnect = False
        await self.bot._disconnect()
        await _cancel_ws_cache_task(self.bot)
        self._message_cache.clear()
        self._user_cache.clear()
        self._group_cache.clear()
        return True

    async def is_muted(self, group_id: int | None = None) -> bool:
        return False

    async def _standard_message_context(self, raw: dict) -> dict:
        data = raw['event']
        cached = self._message_cache.get(data['message_id'])
        if cached:
            return {'chat_type': cached.chat_type, 'chat_id': cached.chat_id, 'group': cached.group}
        tenant_key = (raw.get('header') or {}).get('tenant_key')
        option = await asyncio.to_thread(self.request_option, tenant_key)
        chat_id = data.get('chat_id')
        if not chat_id:
            request = GetMessageRequest.builder().message_id(data['message_id']).build()
            response = await self.api_client.im.v1.message.aget(request, option)
            if not response.success() or not response.data or not response.data.items:
                raise RuntimeError(f'Lark message context lookup failed: {response.code} {response.msg}')
            chat_id = response.data.items[0].chat_id
        request = GetChatRequest.builder().chat_id(chat_id).build()
        response = await self.api_client.im.v1.chat.aget(request, option)
        if not response.success() or not response.data:
            raise RuntimeError(f'Lark chat context lookup failed: {response.code} {response.msg}')
        mode = response.data.chat_mode
        if mode not in {'group', 'p2p'}:
            raise RuntimeError(f'Lark chat context has unknown chat mode: {mode}')
        is_group = mode == 'group'
        return {
            'chat_type': platform_entities.ChatType.GROUP if is_group else platform_entities.ChatType.PRIVATE,
            'chat_id': chat_id,
            'group': platform_entities.UserGroup(id=chat_id, name=response.data.name or '') if is_group else None,
        }

    async def _handle_standard_event(self, raw: dict):
        event_type = (raw.get('header') or {}).get('event_type', 'unknown')
        await self.logger.info(f'Lark event received: {event_type}')
        try:
            await self._process_standard_event(raw)
        except Exception:
            await self.logger.error(f'Lark event processing failed ({event_type}): {traceback.format_exc()}')
            raise

    async def _process_standard_event(self, raw: dict):
        event_type = raw['header']['event_type']
        context = None
        if event_type.startswith('im.message.'):
            try:
                context = await self._standard_message_context(raw)
            except Exception as exc:
                # Preserve the event without falsely classifying an unknown conversation as a private chat.
                await self.logger.warning(f'Lark {event_type}: {exc}; forwarding original platform event')
                await self._dispatch_eba_event(LarkEventConverter.platform_specific(raw, event_type, raw))
                return
        events = LarkEventConverter.standard_events(raw, context)
        if not events:
            await self.logger.warning(f'Lark {event_type}: no standard events could be extracted')
        for event in events:
            if isinstance(event, (platform_events.GroupInfoUpdatedEvent, platform_events.BotRemovedFromGroupEvent)):
                self._group_cache.pop(str(event.group.id), None)
            await self._dispatch_eba_event(event)
        await self.logger.info(f'Lark event dispatched: {event_type}, count={len(events)}')
        if event_type == 'im.message.recalled_v1':
            self._message_cache.pop(raw['event']['message_id'], None)

    async def _handle_bot_added_event(self, event: lark_oapi.im.v1.P2ImChatMemberBotAddedV1):
        chat_id = event.event.chat_id
        operator = event.event.operator_id
        operator_id = getattr(operator, 'open_id', None) or getattr(operator, 'user_id', None)
        await self._dispatch_eba_event(LarkEventConverter.bot_invited_to_group(event, chat_id, operator_id))
        try:
            await self._send_bot_added_welcome(chat_id, getattr(event.header, 'tenant_key', None))
        except Exception:
            await self.logger.warning(f'Lark bot_added_welcome failed: {traceback.format_exc()}')

    async def _get_bot_open_id(self, tenant_key: str | None) -> str:
        key = tenant_key or ''
        async with self._bot_identity_lock:
            if key in self._bot_open_ids:
                return self._bot_open_ids[key]
            request = (
                lark_oapi.BaseRequest.builder()
                .http_method(lark_oapi.HttpMethod.GET)
                .uri('/open-apis/bot/v3/info')
                .token_types({lark_oapi.AccessTokenType.TENANT})
                .build()
            )
            option = await asyncio.to_thread(self.request_option, tenant_key)
            response = await self.api_client.arequest(request, option)
            if not response.success():
                raise RuntimeError(f'Lark bot identity lookup failed: {response.code} {response.msg}')
            bot_info = json.loads(response.raw.content).get('bot') or {}
            open_id = bot_info.get('open_id') or bot_info.get('openid')
            if not isinstance(open_id, str) or not open_id:
                raise RuntimeError('Lark bot identity response is missing open_id')
            # Keep a stable adapter identity across tenant-specific callbacks.
            if not self._bot_open_ids:
                self.bot_account_id = open_id
            self._bot_open_ids[key] = open_id
            return open_id

    def _normalize_bot_mention(self, event, open_id: str) -> None:
        if event is not None:
            for component in event.message_chain:
                if isinstance(component, platform_message.At) and str(component.target) == open_id:
                    component.target = self.bot_account_id

    async def _handle_message_event(self, event: lark_oapi.im.v1.P2ImMessageReceiveV1):
        try:
            tenant_key = getattr(getattr(event, 'header', None), 'tenant_key', None)
            open_id = await self._get_bot_open_id(tenant_key if self.config.get('app_type', 'self') == 'isv' else None)
            eba_event = await self.event_converter.target2yiri(event, self.api_client)
            if not eba_event:
                return
            self._normalize_bot_mention(eba_event, open_id)
            if platform_events.FriendMessage in self.listeners or platform_events.GroupMessage in self.listeners:
                legacy_event = eba_event.to_legacy_event()
                if legacy_event and type(legacy_event) in self.listeners:
                    # Isolate list mutations on the legacy chain without duplicating media payloads.
                    legacy_event = legacy_event.model_copy(
                        update={'message_chain': platform_message.MessageChain(list(eba_event.message_chain))}
                    )
                    await self.listeners[type(legacy_event)](legacy_event, self)
            self._cache_event(eba_event)
            await self._dispatch_eba_event(eba_event)
        except Exception:
            await self.logger.error(f'Error in lark message event: {traceback.format_exc()}')

    async def _dispatch_eba_event(self, event: platform_events.Event):
        for event_type in (type(event), platform_events.EBAEvent, platform_events.Event):
            callback = self.listeners.get(event_type)
            if callback:
                await callback(event, self)
                return

    @classmethod
    def _strip_chain_inline_media(
        cls,
        chain: platform_message.MessageChain,
    ) -> tuple[platform_message.MessageChain, bool]:
        """Return a chain with inline base64 media payloads cleared for bounded caching."""
        changed = False
        new_components: list[platform_message.MessageComponent] = []
        for component in chain:
            if isinstance(component, (platform_message.Image, platform_message.Voice, platform_message.File)):
                if getattr(component, 'base64', None):
                    new_components.append(component.model_copy(update={'base64': None}))
                    changed = True
                else:
                    new_components.append(component)
            elif isinstance(component, platform_message.Quote) and component.origin:
                stripped_origin, origin_changed = cls._strip_chain_inline_media(component.origin)
                if origin_changed:
                    new_components.append(component.model_copy(update={'origin': stripped_origin}))
                    changed = True
                else:
                    new_components.append(component)
            elif isinstance(component, platform_message.Forward) and component.node_list:
                nodes_changed = False
                new_nodes = []
                for node in component.node_list:
                    if node.message_chain:
                        stripped_node_chain, node_changed = cls._strip_chain_inline_media(node.message_chain)
                        if node_changed:
                            new_nodes.append(node.model_copy(update={'message_chain': stripped_node_chain}))
                            nodes_changed = True
                        else:
                            new_nodes.append(node)
                    else:
                        new_nodes.append(node)
                if nodes_changed:
                    new_components.append(component.model_copy(update={'node_list': new_nodes}))
                    changed = True
                else:
                    new_components.append(component)
            else:
                new_components.append(component)
        if not changed:
            return chain, False
        return platform_message.MessageChain(new_components), True

    @classmethod
    def _strip_inline_media_for_cache(
        cls,
        event: platform_events.MessageReceivedEvent,
    ) -> platform_events.MessageReceivedEvent:
        """Build a lightweight cached event copy without retaining multi-MB base64 blobs."""
        stripped_chain, changed = cls._strip_chain_inline_media(event.message_chain)
        if not changed:
            return event
        return event.model_copy(update={'message_chain': stripped_chain})

    def _store_cached_message(self, event: platform_events.MessageReceivedEvent) -> None:
        key = str(event.message_id)
        self._message_cache.pop(key, None)
        self._message_cache[key] = self._strip_inline_media_for_cache(event)
        while len(self._message_cache) > self._MAX_MESSAGE_CACHE_SIZE:
            self._message_cache.pop(next(iter(self._message_cache)), None)

    def _cache_event(self, event: platform_events.Event):
        if not isinstance(event, platform_events.MessageReceivedEvent):
            return
        self._store_cached_message(event)
        user_key = str(event.sender.id)
        self._user_cache.pop(user_key, None)
        self._user_cache[user_key] = event.sender
        if event.group:
            group_key = str(event.group.id)
            self._group_cache.pop(group_key, None)
            self._group_cache[group_key] = event.group
        for cache in (
            self._user_cache,
            self._group_cache,
        ):
            while len(cache) > self._MAX_METADATA_CACHE_SIZE:
                cache.pop(next(iter(cache)), None)

    def _handle_card_action_sync(self, event):
        interaction_event = interaction_event_from_callback(event)
        if interaction_event is not None:
            self._submit_coro(self._dispatch_eba_event(interaction_event))
            from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

            return P2CardActionTriggerResponse(self._interaction_action_response(interaction_event))
        feedback_event = self._feedback_event_from_callback(event)
        if feedback_event and platform_events.FeedbackEvent in self.listeners:
            self._submit_coro(self.listeners[platform_events.FeedbackEvent](feedback_event, self))
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

        return P2CardActionTriggerResponse(
            {'toast': {'type': 'success', 'content': adapter_t(self, 'Thank you for your feedback')}}
        )

    def _interaction_action_response(self, event: platform_events.InteractionCallbackEvent) -> dict[str, typing.Any]:
        response: dict[str, typing.Any] = {
            'toast': {'type': 'success', 'content': adapter_t(self, 'Submitted')},
        }
        if not event.raw_submission.get('cardkit'):
            response['card'] = {
                'type': 'raw',
                'data': {
                    'config': {'wide_screen_mode': True},
                    'elements': [
                        {
                            'tag': 'div',
                            'text': {'tag': 'lark_md', 'content': '**' + adapter_t(self, 'Submitted') + '**'},
                        }
                    ],
                },
            }
        return response

    def _schedule_inbound_event(self, coro) -> None:
        for task in tuple(self.inbound_event_tasks):
            if task.done():
                self.inbound_event_tasks.discard(task)
        if len(self.inbound_event_tasks) >= self._MAX_INBOUND_EVENTS:
            coro.close()
            return
        task = asyncio.create_task(coro)
        self.inbound_event_tasks.add(task)

        def done(done_task: asyncio.Task) -> None:
            self.inbound_event_tasks.discard(done_task)
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(done)

    def _schedule_threadsafe_event(self, coro):
        """Submit one bounded callback from the Lark SDK's sync boundary."""

        with self.threadsafe_event_lock:
            for future in tuple(self.threadsafe_event_futures):
                if future.done():
                    self.threadsafe_event_futures.discard(future)
            if len(self.threadsafe_event_futures) >= self._MAX_INBOUND_EVENTS:
                coro.close()
                return None
            future = asyncio.run_coroutine_threadsafe(coro, self.event_loop)
            self.threadsafe_event_futures.add(future)

        def done(done_future) -> None:
            with self.threadsafe_event_lock:
                self.threadsafe_event_futures.discard(done_future)
            if not done_future.cancelled():
                done_future.exception()

        future.add_done_callback(done)
        return future

    def _submit_coro(self, coro):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self.event_loop
            if loop and loop.is_running():
                self._schedule_threadsafe_event(coro)
                return
            coro.close()
            raise
        else:
            self._schedule_inbound_event(coro)

    def _feedback_event_from_callback(self, event) -> platform_events.FeedbackEvent | None:
        value = getattr(getattr(event.event, 'action', None), 'value', {}) or {}
        return self._feedback_event(
            raw=event,
            feedback_id=getattr(event.header, 'event_id', str(uuid.uuid4())),
            feedback_value=value.get('feedback', ''),
            user_id=getattr(getattr(event.event, 'operator', None), 'open_id', None),
            chat_id=getattr(getattr(event.event, 'context', None), 'open_chat_id', None),
            message_id=getattr(getattr(event.event, 'context', None), 'open_message_id', None),
        )

    def _feedback_event_from_webhook(self, data: dict) -> platform_events.FeedbackEvent | None:
        event = data.get('event', {})
        value = event.get('action', {}).get('value', {}) or {}
        operator = event.get('operator', {})
        context = event.get('context', {})
        return self._feedback_event(
            raw=data,
            feedback_id=data.get('header', {}).get('event_id', str(uuid.uuid4())),
            feedback_value=value.get('feedback', ''),
            user_id=operator.get('open_id') or operator.get('user_id'),
            chat_id=context.get('open_chat_id'),
            message_id=context.get('open_message_id'),
        )

    def _feedback_event(
        self,
        raw,
        feedback_id: str,
        feedback_value: str,
        user_id: str | None,
        chat_id: str | None,
        message_id: str | None,
    ) -> platform_events.FeedbackEvent | None:
        if feedback_value == '有帮助':
            feedback_type = 1
        elif feedback_value == '无帮助':
            feedback_type = 2
        else:
            return None
        return platform_events.FeedbackEvent(
            feedback_id=feedback_id,
            feedback_type=feedback_type,
            feedback_content=feedback_value,
            user_id=user_id,
            session_id=f'group_{chat_id}' if chat_id else (f'person_{user_id}' if user_id else None),
            message_id=message_id,
            stream_id=self.reply_to_monitoring_msg.get(message_id, (None, 0))[0] if message_id else None,
            source_platform_object=raw,
        )

    async def _send_bot_added_welcome(self, chat_id: str, tenant_key: str | None):
        welcome = self.config.get('bot_added_welcome', '')
        if not welcome or not chat_id:
            return
        content = {'zh_Hans': {'title': '', 'content': [[{'tag': 'md', 'text': welcome}]]}}
        request = (
            CreateMessageRequest.builder()
            .receive_id_type('chat_id')
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .content(json.dumps(content, ensure_ascii=False))
                .msg_type('post')
                .uuid(str(uuid.uuid4()))
                .build()
            )
            .build()
        )
        response: CreateMessageResponse = await self.api_client.im.v1.message.acreate(
            request, self.request_option(tenant_key)
        )
        if not response.success():
            await self.logger.warning(f'Lark bot_added_welcome failed: {response.code} {response.msg}')

    def _tenant_key_from_source(self, event: platform_events.Event) -> str | None:
        source = getattr(event, 'source_platform_object', None)
        header = getattr(source, 'header', None)
        return getattr(header, 'tenant_key', None)

    def _message_id_from_source(self, event: platform_events.Event) -> str:
        message_id = getattr(event, 'message_id', None)
        if message_id:
            return str(message_id)
        source = getattr(event, 'source_platform_object', None)
        source_event = getattr(source, 'event', None)
        message = getattr(source_event, 'message', None) if source_event else None
        message_id = getattr(message, 'message_id', None)
        if message_id:
            return str(message_id)
        context = getattr(source_event, 'context', None) if source_event else None
        message_id = getattr(context, 'open_message_id', None)
        if message_id:
            return str(message_id)
        if isinstance(source, dict):
            source_event_data = source.get('event') if isinstance(source.get('event'), dict) else source
            context_data = source_event_data.get('context') if isinstance(source_event_data, dict) else None
            if isinstance(context_data, dict) and context_data.get('open_message_id'):
                return str(context_data['open_message_id'])
        raise RuntimeError('Lark message source does not contain message_id')
