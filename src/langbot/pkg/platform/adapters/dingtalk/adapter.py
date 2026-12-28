from __future__ import annotations

import json
import time
import traceback
import typing

import dingtalk_stream
import pydantic

from .subscriptions import DingTalkSubscriptionHandler

from langbot.libs.dingtalk_api.api import DingTalkClient, is_stream_card_configured
from langbot.libs.dingtalk_api.dingtalkevent import DingTalkEvent
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger
from langbot.pkg.i18n.adapters import localized_adapter
from langbot.pkg.platform.adapters.dingtalk.api_impl import DingTalkAPIMixin
from langbot.pkg.platform.adapters.dingtalk.event_converter import DingTalkEventConverter
from langbot.pkg.platform.adapters.dingtalk.message_converter import DingTalkMessageConverter
from langbot.pkg.platform.adapters.dingtalk.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.adapters.dingtalk.interaction import (
    acknowledge_interaction,
    interaction_delivery_capabilities,
    interaction_event_from_native,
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


class DingTalkCardCallbackHandler(dingtalk_stream.CallbackHandler):
    def __init__(self, adapter: 'DingTalkAdapter'):
        super().__init__()
        self.adapter = adapter

    async def process(self, message: dingtalk_stream.CallbackMessage):
        raw = message.data if isinstance(message.data, dict) else {}
        content = raw.get('content')
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except json.JSONDecodeError:
                content = {}
        content = dict(content) if isinstance(content, dict) else {}
        content['_raw_callback'] = raw
        extension = raw.get('extension')
        if isinstance(extension, str):
            try:
                extension = json.loads(extension)
            except json.JSONDecodeError:
                extension = {}
        track_id = str(raw.get('outTrackId') or '')
        matched = track_id in self.adapter.interaction_callback_contexts
        self.logger.info(
            'DingTalk card callback: topic=%s track=%s keys=%s content_keys=%s context_matched=%s',
            getattr(message.headers, 'topic', None),
            track_id,
            sorted(raw),
            sorted(content),
            matched,
        )
        event = DingTalkEvent.from_payload(
            {
                'conversation_type': 'CardCallback',
                'Type': 'card_callback',
                'timestamp': float(message.headers.time or 0) / 1000,
                'CardCallback': {
                    'extension': extension if isinstance(extension, dict) else {},
                    'corp_id': raw.get('corpId'),
                    'user_id': raw.get('userId'),
                    'content': content,
                    'space_id': raw.get('openSpaceId') or raw.get('spaceId'),
                    'card_instance_id': track_id,
                },
            }
        )
        if event is not None:
            interaction = interaction_event_from_native(event, self.adapter.interaction_callback_contexts)
            if interaction is not None:
                try:
                    await self.adapter._dispatch_eba_event(interaction)
                except Exception:
                    self.logger.exception('DingTalk card callback dispatch failed: track=%s', track_id)
                    return 500, 'Card callback dispatch failed'
            elif matched:
                self.logger.warning('DingTalk card callback could not be parsed: track=%s', track_id)
                return 500, 'Card callback could not be parsed'
            else:
                self.logger.info('DingTalk card callback has no active interaction: track=%s', track_id)
        return dingtalk_stream.AckMessage.STATUS_OK, 'OK'


class DingTalkAdapter(DingTalkAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    bot: DingTalkClient = pydantic.Field(exclude=True)

    message_converter: DingTalkMessageConverter = DingTalkMessageConverter()
    event_converter: DingTalkEventConverter = DingTalkEventConverter()

    config: dict
    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = {}
    card_instance_id_dict: dict = {}
    _message_cache: dict[str, platform_events.MessageReceivedEvent] = {}
    _user_cache: dict[str, platform_entities.User] = {}
    _group_cache: dict[str, platform_entities.UserGroup] = {}
    interaction_callback_contexts: dict[str, dict[str, typing.Any]] = {}

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger):
        required_keys = ['client_id', 'client_secret']
        missing_keys = [key for key in required_keys if key not in config]
        if missing_keys:
            raise Exception('钉钉缺少相关配置项，请查看文档或联系管理员')

        bot = DingTalkClient(
            client_id=config['client_id'],
            client_secret=config['client_secret'],
            robot_name=config.get('robot_name', ''),
            robot_code=config.get('robot_code', ''),
            markdown_card=config.get('markdown_card', True),
            logger=logger,
            card_template_id=str(config.get('reply_card_template_id') or ''),
        )
        super().__init__(
            config=config,
            logger=logger,
            card_instance_id_dict={},
            bot_account_id=config['client_id'],
            bot=bot,
            listeners={},
            _message_cache={},
            _user_cache={},
            _group_cache={},
            interaction_callback_contexts={},
        )
        self._register_native_handlers()

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'feedback.received',
            'group.member_joined',
            'group.member_left',
            'group.info_updated',
            'dingtalk.card_action',
            'platform.specific',
            'interaction.callback',
        ]

    def get_supported_apis(self) -> list[str]:
        apis = [
            'send_message',
            'reply_message',
            'get_message',
            'get_group_info',
            'get_group_list',
            'get_group_member_info',
            'get_user_info',
            'get_friend_list',
            'get_file_url',
            'call_platform_api',
        ]
        if hasattr(self.bot, 'create_and_deliver_ai_card'):
            apis.extend(['send_interaction', 'get_interaction_capabilities'])
            if hasattr(self.bot, 'update_ai_card'):
                apis.append('update_interaction')
        return apis

    def get_interaction_capabilities(self) -> dict[str, typing.Any]:
        return interaction_delivery_capabilities()

    @localized_adapter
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

    @localized_adapter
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

    async def send_message(
        self,
        target_type: str,
        target_id: str,
        message: platform_message.MessageChain,
    ) -> platform_events.MessageResult:
        markdown_enabled = self.config.get('markdown_card', False)
        content, _ = await DingTalkMessageConverter.yiri2target(message, markdown_enabled)
        if target_type in ('person', 'private'):
            raw = await self.bot.send_proactive_message_to_one(target_id, content)
        elif target_type == 'group':
            raw = await self.bot.send_proactive_message_to_group(target_id, content)
        else:
            raise ValueError(f'Unsupported dingtalk target_type: {target_type}')
        return platform_events.MessageResult(raw=raw if isinstance(raw, dict) else {'result': raw})

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ) -> platform_events.MessageResult:
        assert isinstance(message_source.source_platform_object, DingTalkEvent)
        incoming_message = message_source.source_platform_object.incoming_message
        markdown_enabled = self.config.get('markdown_card', False)
        text_message = platform_message.MessageChain(
            [
                part
                for part in message
                if not isinstance(part, (platform_message.Image, platform_message.File, platform_message.Voice))
            ]
        )
        content, at = await DingTalkMessageConverter.yiri2target(text_message, markdown_enabled)
        raw = await self.bot.send_message(content, incoming_message, at)
        await self._send_attachments(message, incoming_message)
        return platform_events.MessageResult(
            message_id=getattr(incoming_message, 'message_id', None),
            raw=raw if isinstance(raw, dict) else {'result': raw},
        )

    async def _send_attachments(self, message, incoming_message):
        failures = []
        for part in message:
            if isinstance(part, (platform_message.Image, platform_message.File, platform_message.Voice)):
                try:
                    await self.bot.send_attachment(part, incoming_message)
                except Exception as exc:
                    failures.append(str(exc))
        if failures:
            raise RuntimeError('; '.join(failures))

    async def reply_message_chunk(
        self,
        message_source: platform_events.MessageEvent,
        bot_message,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
        is_final: bool = False,
    ):
        message_id = bot_message.resp_message_id
        now = time.monotonic()
        last_updates = getattr(self, '_card_last_updates', None)
        if last_updates is None:
            self._card_last_updates = last_updates = {}
        if not is_final and now - last_updates.get(message_id, 0) < 0.35:
            return
        last_updates[message_id] = now

        markdown_enabled = self.config.get('markdown_card', False)
        text_message = platform_message.MessageChain(
            [
                part
                for part in message
                if not isinstance(part, (platform_message.Image, platform_message.File, platform_message.Voice))
            ]
        )
        content, _ = await DingTalkMessageConverter.yiri2target(text_message, markdown_enabled)
        card_instance, card_instance_id = self.card_instance_id_dict[message_id]
        if not content and bot_message.content:
            content = bot_message.content
        last_texts = getattr(self, '_card_last_texts', None)
        if last_texts is None:
            self._card_last_texts = last_texts = {}
        if content:
            await self.bot.send_card_message(card_instance, card_instance_id, content, is_final)
            last_texts[message_id] = content
        elif is_final and not bot_message.tool_calls:
            # A final chunk without text (attachments only, or a run with no
            # output) must still end the card's loading state.
            await self.bot.send_card_message(card_instance, card_instance_id, last_texts.get(message_id, ''), True)
        if is_final and not bot_message.tool_calls:
            self.card_instance_id_dict.pop(message_id)
            last_updates.pop(message_id, None)
            last_texts.pop(message_id, None)
            await self._send_attachments(message, message_source.source_platform_object.incoming_message)

    @localized_adapter
    async def create_message_card(self, message_id, event):
        while len(self.card_instance_id_dict) >= 1000:
            oldest_id = next(iter(self.card_instance_id_dict))
            self.card_instance_id_dict.pop(oldest_id, None)
            getattr(self, '_card_last_updates', {}).pop(oldest_id, None)
            getattr(self, '_card_last_texts', {}).pop(oldest_id, None)
        incoming_message = event.source_platform_object.incoming_message
        card_instance, card_instance_id = await self.bot.create_and_card(incoming_message)
        self.card_instance_id_dict[message_id] = (card_instance, card_instance_id)
        return True

    @localized_adapter
    async def create_message_card_for_target(self, message_id: str, target_type: str, target_id: str) -> bool:
        card_instance, card_instance_id = await self.bot.create_and_card_for_target(target_type, target_id)
        self.card_instance_id_dict[message_id] = (card_instance, card_instance_id)
        return True

    async def reply_message_chunk_for_target(self, *, message_id: str, content: str, is_final: bool) -> None:
        now = time.monotonic()
        last_updates = getattr(self, '_card_last_updates', None)
        if last_updates is None:
            self._card_last_updates = last_updates = {}
        if not is_final and now - last_updates.get(message_id, 0) < 0.35:
            return
        card_instance, card_instance_id = self.card_instance_id_dict[message_id]
        await self.bot.send_card_message(card_instance, card_instance_id, content, is_final)
        last_updates[message_id] = now
        if is_final:
            self.card_instance_id_dict.pop(message_id, None)
            last_updates.pop(message_id, None)

    async def is_stream_output_supported(self) -> bool:
        return is_stream_card_configured(self.config)

    async def call_platform_api(self, action: str, params: dict = {}) -> dict:
        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            raise NotSupportedError(f'call_platform_api:{action}')
        return await handler(self.bot, params)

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

    async def run_async(self):
        await self.logger.info('DingTalk Omni adapter starting')
        await self.bot.start()

    async def kill(self) -> bool:
        self.card_instance_id_dict.clear()
        self.interaction_callback_contexts.clear()
        await self.bot.stop()
        self._message_cache.clear()
        self._user_cache.clear()
        self._group_cache.clear()
        return True

    async def is_muted(self, group_id: int | None = None) -> bool:
        return False

    def _register_native_handlers(self):
        async def on_message(event: DingTalkEvent):
            await self._handle_native_event(event)

        self.bot.client.register_all_event_handler(DingTalkSubscriptionHandler(self))
        self.bot.on_message('FriendMessage')(on_message)
        self.bot.on_message('GroupMessage')(on_message)
        self.bot.client.register_callback_handler(
            dingtalk_stream.CallbackHandler.TOPIC_CARD_CALLBACK,
            DingTalkCardCallbackHandler(self),
        )

    async def _handle_native_event(self, event: DingTalkEvent):
        try:
            self.bot_account_id = getattr(event.incoming_message, 'chatbot_user_id', None) or self.bot_account_id
            interaction_event = interaction_event_from_native(event, self.interaction_callback_contexts)
            if interaction_event is not None:
                await self._dispatch_eba_event(interaction_event)
                return
            await self.logger.debug(
                'DingTalk event received: '
                f'conversation={event.conversation}, message_id={getattr(event.incoming_message, "message_id", None)}'
            )
            if event.conversation in {'FriendMessage', 'GroupMessage'} and (
                platform_events.FriendMessage in self.listeners or platform_events.GroupMessage in self.listeners
            ):
                legacy_event = await self.event_converter.target2legacy(event, self.bot_account_id)
                if legacy_event:
                    callback = self.listeners.get(type(legacy_event))
                    if callback:
                        await callback(legacy_event, self)

            eba_event = await self.event_converter.target2yiri(event, self.bot_account_id)
            if eba_event:
                self._cache_event(eba_event)
                await self._dispatch_eba_event(eba_event)
        except Exception:
            await self.logger.error(f'Error in dingtalk native event: {traceback.format_exc()}')

    async def _dispatch_eba_event(self, event: platform_events.EBAEvent):
        for event_type in (type(event), platform_events.EBAEvent, platform_events.Event):
            callback = self.listeners.get(event_type)
            if callback:
                await callback(event, self)
                return

    def _cache_event(self, event: platform_events.Event):
        if not isinstance(event, platform_events.MessageReceivedEvent):
            return
        self._message_cache[str(event.message_id)] = event
        self._user_cache[str(event.sender.id)] = event.sender
        if event.group:
            self._group_cache[str(event.group.id)] = event.group
        for cache in (
            self._message_cache,
            self._user_cache,
            self._group_cache,
        ):
            while len(cache) > 4096:
                cache.pop(next(iter(cache)), None)
