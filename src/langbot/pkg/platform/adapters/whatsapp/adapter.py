"""WhatsApp Business Cloud API adapter (EBA version).

The adapter is webhook-only: Core routes ``GET`` and ``POST`` on
``/bots/<bot_uuid>`` here, and this module owns the Meta verification
handshake, the ``X-Hub-Signature-256`` check, retry de-duplication and the
fast 200 acknowledgement that keeps Meta from re-delivering.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import hmac
import json
import time
import traceback
import typing

import pydantic
import quart

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.runner.interaction import InteractionHandle, InteractionRequest

from langbot.pkg.core.task_boundary import create_detached_task

from .api_impl import WhatsAppAPIMixin
from .client import WhatsAppAPIError, WhatsAppClient
from .errors import NotSupportedError
from .event_converter import WhatsAppEventConverter
from .interaction import build_interactive_payload, interaction_delivery_capabilities
from .message_converter import OutboundMessage, WhatsAppMessageConverter
from .platform_api import PLATFORM_API_MAP
from .types import (
    ADAPTER_NAME,
    CUSTOMER_SERVICE_WINDOW_SECONDS,
    DEDUPE_MAX_ENTRIES,
    DEDUPE_TTL_SECONDS,
    DEFAULT_MAX_MEDIA_BYTES,
    MAX_INBOUND_TASKS,
    MAX_INTERACTIVE_BODY_LENGTH,
    MAX_WEBHOOK_BODY_BYTES,
    REENGAGEMENT_ERROR_CODE,
    STATUS_ORDER,
    TEMPLATE_PARAMETER_ERROR_CODES,
    is_bsuid,
)

REQUIRED_CONFIG_KEYS = ('access_token', 'phone_number_id', 'waba_id', 'verify_token', 'app_secret')

WEBHOOK_OBJECT = 'whatsapp_business_account'


class WhatsAppAdapter(WhatsAppAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    """WhatsApp Business Cloud API adapter in unified webhook mode."""

    client: typing.Any = pydantic.Field(exclude=True)
    message_converter: WhatsAppMessageConverter = WhatsAppMessageConverter()
    event_converter: WhatsAppEventConverter = pydantic.Field(default_factory=WhatsAppEventConverter)

    config: dict
    bot_uuid: str | None = None
    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = {}
    background_tasks: set = pydantic.Field(default_factory=set, exclude=True)

    _dedupe: collections.OrderedDict = pydantic.PrivateAttr(default_factory=collections.OrderedDict)
    _last_inbound: dict = pydantic.PrivateAttr(default_factory=dict)
    _status_rank: collections.OrderedDict = pydantic.PrivateAttr(default_factory=collections.OrderedDict)
    _interaction_targets: collections.OrderedDict = pydantic.PrivateAttr(default_factory=collections.OrderedDict)
    _runtime: typing.Any = pydantic.PrivateAttr(default=None)

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger):
        missing_keys = [key for key in REQUIRED_CONFIG_KEYS if not config.get(key)]
        if missing_keys:
            raise ValueError(f'WhatsApp adapter missing config: {missing_keys}')

        client = WhatsAppClient(
            config['access_token'],
            str(config['phone_number_id']),
            waba_id=str(config.get('waba_id') or ''),
            graph_api_version=str(config.get('graph_api_version') or ''),
        )
        max_media_bytes = int(config.get('max_media_bytes') or DEFAULT_MAX_MEDIA_BYTES)
        super().__init__(
            config=config,
            logger=logger,
            bot_account_id=str(config['phone_number_id']),
            client=client,
            listeners={},
            background_tasks=set(),
            message_converter=WhatsAppMessageConverter(),
            event_converter=WhatsAppEventConverter(
                client,
                max_media_bytes=max_media_bytes,
                logger=logger,
                # Deferred so the converter can ask this adapter for a stored delivery target.
                interaction_target=lambda message: self.interaction_target(message),
            ),
        )

    def set_bot_uuid(self, bot_uuid: str):
        self.bot_uuid = bot_uuid

    def bind_runtime(self, runtime):
        self._runtime = runtime

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'message.reaction',
            'interaction.callback',
            'platform.specific',
        ]

    def get_supported_apis(self) -> list[str]:
        return [
            'send_message',
            'reply_message',
            'upload_file',
            'call_platform_api',
            'send_interaction',
            'get_interaction_capabilities',
        ]

    # ---- Inbound webhook ----

    async def handle_unified_webhook(self, bot_uuid: str, path: str, request) -> typing.Any:
        if request.method == 'GET':
            return await self._verify_handshake(request)

        declared_length = getattr(request, 'content_length', None)
        if declared_length is not None and int(declared_length) > MAX_WEBHOOK_BODY_BYTES:
            await self.logger.warning('WhatsApp webhook rejected: declared payload exceeds the size limit')
            return quart.Response('Payload too large', status=413)
        body = await request.get_data()
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            await self.logger.warning('WhatsApp webhook rejected: payload exceeds the size limit')
            return quart.Response('Payload too large', status=413)
        if not self._verify_signature(body, request.headers.get('X-Hub-Signature-256', '')):
            await self.logger.warning('WhatsApp webhook rejected: missing or invalid X-Hub-Signature-256')
            return quart.Response('Invalid signature', status=401)
        try:
            payload = await asyncio.to_thread(json.loads, body)
        except (ValueError, RecursionError):
            return quart.Response('Invalid JSON', status=400)
        if not isinstance(payload, dict) or payload.get('object') != WEBHOOK_OBJECT:
            return quart.Response('OK', status=200)

        values = [
            change.get('value')
            for entry in payload.get('entry') or []
            if isinstance(entry, dict)
            for change in entry.get('changes') or []
            # Only the messages field carries items this adapter converts.
            if isinstance(change, dict) and change.get('field') == 'messages' and isinstance(change.get('value'), dict)
        ]
        if not values:
            return quart.Response('OK', status=200)

        for value in values:
            if len(self.background_tasks) >= MAX_INBOUND_TASKS:
                # Meta retries a non-200 answer, which is the backpressure we want here.
                await self.logger.warning('WhatsApp webhook rejected: inbound task limit reached')
                return quart.Response('Busy', status=503)
            metadata = value.get('metadata')
            phone_number_id = str(metadata.get('phone_number_id') or '') if isinstance(metadata, dict) else ''
            if phone_number_id != str(self.config['phone_number_id']):
                await self.logger.warning('WhatsApp webhook ignored: payload belongs to another phone number id')
                continue
            # Detached work must not inherit the request's transaction or tenant scope.
            task = create_detached_task(self._process_value(value), workspace_uuid=self._workspace_uuid())
            self.background_tasks.add(task)
            task.add_done_callback(self.background_tasks.discard)
        # Acknowledge immediately; Meta retries any non-200 answer for up to 7 days.
        return quart.Response('OK', status=200)

    def _workspace_uuid(self) -> str | None:
        return getattr(self._runtime, 'workspace_uuid', None) if self._runtime is not None else None

    async def _verify_handshake(self, request) -> typing.Any:
        args = request.args
        mode = str(args.get('hub.mode', '') or '')
        token = str(args.get('hub.verify_token', '') or '')
        challenge = str(args.get('hub.challenge', '') or '')
        expected = str(self.config['verify_token'])
        # Bytes comparison: compare_digest raises on a non-ASCII str, and these values are untrusted.
        if mode == 'subscribe' and token and hmac.compare_digest(token.encode('utf-8'), expected.encode('utf-8')):
            return quart.Response(challenge, status=200, content_type='text/plain')
        await self.logger.warning('WhatsApp webhook verification rejected: mode or verify token did not match')
        return quart.Response('Forbidden', status=403)

    def _verify_signature(self, body: bytes, signature: str) -> bool:
        if not signature or not signature.startswith('sha256='):
            return False
        digest = hmac.new(str(self.config['app_secret']).encode('utf-8'), body, hashlib.sha256).hexdigest()
        # Bytes comparison: compare_digest raises on a non-ASCII str, and the header is untrusted.
        return hmac.compare_digest(f'sha256={digest}'.encode('ascii'), signature.encode('utf-8', 'replace'))

    async def _process_value(self, value: dict) -> None:
        contacts = value.get('contacts')
        for message in value.get('messages') or []:
            if not isinstance(message, dict):
                continue
            try:
                await self._handle_message(message, contacts)
            except Exception:
                # One malformed item must not cost the rest of the delivery.
                await self.logger.error(f'WhatsApp inbound message failed: {traceback.format_exc()}')
        for status in value.get('statuses') or []:
            if not isinstance(status, dict):
                continue
            try:
                await self._handle_status(status)
            except Exception:
                await self.logger.error(f'WhatsApp inbound status failed: {traceback.format_exc()}')
        if value.get('errors'):
            await self.logger.warning(f'WhatsApp webhook reported errors: {value.get("errors")}')

    async def _handle_message(self, message: dict, contacts: typing.Any) -> None:
        message_id = str(message.get('id') or '')
        if message_id and not self._reserve(message_id):
            return
        chat_id = str(message.get('group_id') or message.get('from') or message.get('from_user_id') or '')
        if chat_id:
            self._remember_inbound(chat_id, message.get('timestamp'))

        event = await self.event_converter.target2yiri(message, contacts=contacts)
        if event is None:
            return
        if isinstance(event, platform_events.MessageReceivedEvent):
            legacy_event = event.to_legacy_event()
            listener = self.listeners.get(type(legacy_event))
            if listener:
                await listener(legacy_event, self)
        await self._dispatch_eba_event(event)

    async def _handle_status(self, status: dict) -> None:
        message_id = str(status.get('id') or '')
        state = str(status.get('status') or '')
        if message_id and not self._reserve(f'{message_id}:{state}'):
            return
        if not self._status_advances(message_id, state):
            return
        event = await self.event_converter.target2yiri(status)
        if event is not None:
            await self._dispatch_eba_event(event)

    async def _dispatch_eba_event(self, event: platform_events.EBAEvent) -> None:
        for event_type in (type(event), platform_events.EBAEvent, platform_events.Event):
            callback = self.listeners.get(event_type)
            if callback:
                await callback(event, self)
                return

    # ---- Inbound bookkeeping ----

    def _reserve(self, key: str) -> bool:
        """Claim an idempotency key; False when Meta re-delivered it."""
        now = time.monotonic()
        seen_at = self._dedupe.get(key)
        if seen_at is not None:
            if now - seen_at < DEDUPE_TTL_SECONDS:
                return False
            self._dedupe.pop(key, None)
        self._dedupe[key] = now
        while len(self._dedupe) > DEDUPE_MAX_ENTRIES:
            self._dedupe.popitem(last=False)
        return True

    def _remember_inbound(self, chat_id: str, timestamp: typing.Any) -> None:
        try:
            moment = float(timestamp or time.time())
        except (TypeError, ValueError):
            moment = time.time()
        self._last_inbound.pop(chat_id, None)
        self._last_inbound[chat_id] = moment
        while len(self._last_inbound) > DEDUPE_MAX_ENTRIES:
            self._last_inbound.pop(next(iter(self._last_inbound)), None)

    def _status_advances(self, message_id: str, state: str) -> bool:
        """Reject a status webhook that would move a message backwards."""
        rank = STATUS_ORDER.get(state, 0)
        if not message_id or not rank:
            return True
        previous = self._status_rank.get(message_id, 0)
        if rank <= previous:
            return False
        self._status_rank.pop(message_id, None)
        self._status_rank[message_id] = rank
        while len(self._status_rank) > DEDUPE_MAX_ENTRIES:
            self._status_rank.popitem(last=False)
        return True

    def _remember_interaction_target(self, message_id: str, target_type: str, target_id: str) -> None:
        """Keep the exact delivery target so a callback rebuilds Core's conversation id."""
        if not message_id:
            return
        self._interaction_targets.pop(message_id, None)
        self._interaction_targets[message_id] = (target_type, target_id)
        while len(self._interaction_targets) > DEDUPE_MAX_ENTRIES:
            self._interaction_targets.popitem(last=False)

    # ---- Outbound ----

    def _envelope(
        self,
        target_type: str,
        target_id: str,
        message_type: str,
        body: dict,
        *,
        context_message_id: str | None = None,
    ) -> dict:
        payload: dict[str, typing.Any] = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'group' if str(target_type) == 'group' else 'individual',
            'type': message_type,
            message_type: body,
        }
        # Users who adopted a username are addressed by their business-scoped id.
        if payload['recipient_type'] == 'individual' and is_bsuid(target_id):
            payload['recipient'] = str(target_id)
        else:
            payload['to'] = str(target_id)
        if context_message_id:
            payload['context'] = {'message_id': str(context_message_id)}
        return payload

    async def send_raw(
        self,
        target_type: str,
        target_id: str,
        message_type: str,
        body: dict,
        *,
        context_message_id: str | None = None,
    ) -> dict:
        """Send one already-built message and return Meta's response."""
        payload = self._envelope(target_type, target_id, message_type, body, context_message_id=context_message_id)
        response = await self.client.send_payload(payload)
        # Meta nests the id under ``messages``; surface it so telemetry can read the outcome.
        if isinstance(response, dict) and not response.get('message_id'):
            message_id = _response_message_id(response)
            if message_id:
                response['message_id'] = message_id
        return response

    async def send_message(
        self,
        target_type: str,
        target_id: str,
        message: platform_message.MessageChain,
    ) -> platform_events.MessageResult:
        outbound = await self.message_converter.yiri2target(message)
        return await self._send_outbound(target_type, target_id, outbound)

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ) -> platform_events.MessageResult:
        raw = await WhatsAppEventConverter.yiri2target(message_source)
        raw = raw if isinstance(raw, dict) else {}
        target_type, target_id = self._reply_target(message_source, raw)
        if not target_id:
            raise NotSupportedError('reply_message:whatsapp_missing_target')
        outbound = await self.message_converter.yiri2target(message)
        quote_message_id = str(raw.get('id') or '') if quote_origin else None
        return await self._send_outbound(target_type, target_id, outbound, quote_message_id=quote_message_id)

    @staticmethod
    def _reply_target(message_source: typing.Any, raw: dict) -> tuple[str, str]:
        sender = getattr(message_source, 'sender', None)
        group = getattr(message_source, 'group', None) or getattr(sender, 'group', None)
        group_id = str(getattr(group, 'id', '') or raw.get('group_id') or '')
        if group_id:
            return 'group', group_id
        chat_id = str(getattr(message_source, 'chat_id', '') or raw.get('from') or raw.get('from_user_id') or '')
        if not chat_id:
            chat_id = str(getattr(sender, 'id', '') or '')
        return 'person', chat_id

    async def _send_outbound(
        self,
        target_type: str,
        target_id: str,
        messages: list[OutboundMessage],
        *,
        quote_message_id: str | None = None,
    ) -> platform_events.MessageResult:
        if not messages:
            return platform_events.MessageResult(raw={'sent': 0, 'message_id': ''})

        template_name = str(self.config.get('fallback_template_name') or '')
        if template_name and self._window_expired(target_id):
            await self.logger.warning(
                'WhatsApp customer service window is closed; sending the configured template instead'
            )
            return await self._send_template_fallback(target_type, target_id, messages, template_name)

        responses: list[dict] = []
        message_id = ''
        try:
            for index, outbound in enumerate(messages):
                body = dict(outbound.body)
                if outbound.media is not None:
                    body['id'] = await self.client.upload_media(
                        outbound.media.content, outbound.media.filename, outbound.media.mime_type
                    )
                context_message_id = outbound.context_message_id or (quote_message_id if index == 0 else None)
                response = await self.send_raw(
                    target_type, target_id, outbound.type, body, context_message_id=context_message_id
                )
                responses.append(response)
                message_id = _response_message_id(response) or message_id
        except WhatsAppAPIError as exc:
            if exc.code != REENGAGEMENT_ERROR_CODE or not template_name or responses:
                raise
            await self.logger.warning(
                'WhatsApp rejected a free-form message outside the customer service window; '
                'sending the configured template instead'
            )
            return await self._send_template_fallback(target_type, target_id, messages, template_name)

        return platform_events.MessageResult(
            message_id=message_id or None,
            raw={'message_id': message_id, 'sent': len(responses), 'responses': responses},
        )

    def _window_expired(self, chat_id: str) -> bool:
        last_inbound = self._last_inbound.get(str(chat_id))
        if last_inbound is None:
            # Nothing known yet: try the free-form message and let Meta decide.
            return False
        return (time.time() - last_inbound) >= CUSTOMER_SERVICE_WINDOW_SECONDS

    async def _send_template_fallback(
        self,
        target_type: str,
        target_id: str,
        messages: list[OutboundMessage],
        template_name: str,
    ) -> platform_events.MessageResult:
        language = str(self.config.get('fallback_template_language') or 'en_US')
        text = ''.join(item.body.get('body', '') for item in messages if item.type == 'text')
        if any(item.type != 'text' for item in messages):
            await self.logger.warning('WhatsApp template fallback carries text only; media in this reply is dropped')
        if len(text) > MAX_INTERACTIVE_BODY_LENGTH:
            await self.logger.warning(
                f'WhatsApp template fallback truncates the reply to {MAX_INTERACTIVE_BODY_LENGTH} characters'
            )
        parameters = [text[:MAX_INTERACTIVE_BODY_LENGTH]] if text.strip() else None
        try:
            response = await self.send_raw(
                target_type,
                target_id,
                'template',
                WhatsAppMessageConverter.template_body(template_name, language, parameters),
            )
        except WhatsAppAPIError as exc:
            if exc.code not in TEMPLATE_PARAMETER_ERROR_CODES or not parameters:
                raise
            # A template without variables rejects a body parameter; retry without components.
            response = await self.send_raw(
                target_type,
                target_id,
                'template',
                WhatsAppMessageConverter.template_body(template_name, language),
            )
        message_id = _response_message_id(response)
        return platform_events.MessageResult(
            message_id=message_id or None,
            raw={'message_id': message_id, 'sent': 1, 'template': template_name, 'responses': [response]},
        )

    # ---- Interactions ----

    def get_interaction_capabilities(self) -> dict[str, typing.Any]:
        # Core reads this as a plain dict in both places that consume it.
        return interaction_delivery_capabilities().model_dump(mode='json')

    async def send_interaction(
        self,
        target_type: str,
        target_id: str,
        request: InteractionRequest,
        callback_token: str,
        reply_to: str | None = None,
    ) -> InteractionHandle:
        if str(target_type) == 'group':
            # Meta excludes interactive messages from group sends, and a text fallback here
            # would never be consumed as the answer to the pending interaction.
            raise NotSupportedError('send_interaction:whatsapp_group_targets_do_not_support_interactive_messages')
        if self._window_expired(str(target_id)):
            # An interactive message is free-form and cannot be replaced by a template.
            raise WhatsAppAPIError(
                REENGAGEMENT_ERROR_CODE,
                're_engagement_message',
                'The 24-hour customer service window is closed, so no interactive message can be sent',
            )
        interactive = build_interactive_payload(request, callback_token)
        response = await self.send_raw(target_type, target_id, 'interactive', interactive, context_message_id=reply_to)
        message_id = _response_message_id(response)
        self._remember_interaction_target(message_id, str(target_type), str(target_id))
        # Only the delivery target is retained: WhatsApp never updates a sent interaction,
        # and the full request would bloat the stored delivery result.
        return InteractionHandle(
            message_id=message_id or None,
            context={'target_type': str(target_type), 'target_id': str(target_id)},
        )

    def interaction_target(self, message: dict) -> tuple[str, str] | None:
        """Recover the delivery target Core stored for an outbound interactive message."""
        context = message.get('context')
        referenced = str(context.get('id') or '') if isinstance(context, dict) else ''
        return self._interaction_targets.get(referenced) if referenced else None

    # ---- Pass-through API ----

    async def call_platform_api(self, action: str, params: dict = {}) -> dict:
        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            raise NotSupportedError(f'call_platform_api:{action}')
        return await handler(self, dict(params or {}))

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
        registered = self.listeners.get(event_type)
        if registered is callback:
            self.listeners.pop(event_type, None)

    # ---- Lifecycle ----

    async def run_async(self):
        try:
            info = await self.client.get_phone_number_info()
            display = str(info.get('display_phone_number') or '')
            if display:
                await self.logger.info(f'WhatsApp business number {display} is connected')
        except Exception as exc:
            await self.logger.warning(
                f'WhatsApp adapter could not read its phone number ({type(exc).__name__}); '
                'the access token or phone number id may be wrong'
            )
        await self.logger.info(f'{ADAPTER_NAME} adapter running in unified webhook mode')
        while True:
            await asyncio.sleep(1)

    async def kill(self) -> bool:
        for task in list(self.background_tasks):
            task.cancel()
        if self.background_tasks:
            await asyncio.gather(*self.background_tasks, return_exceptions=True)
        self.background_tasks.clear()
        self._dedupe.clear()
        self._last_inbound.clear()
        self._status_rank.clear()
        self._interaction_targets.clear()
        return True

    async def is_muted(self, group_id: int | None = None) -> bool:
        return False


def _response_message_id(response: typing.Any) -> str:
    if not isinstance(response, dict):
        return ''
    messages = response.get('messages')
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        return str(messages[0].get('id') or '')
    return ''
