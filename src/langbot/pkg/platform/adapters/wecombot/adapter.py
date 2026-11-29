from __future__ import annotations

from langbot.pkg.platform.sources.wecombot import WecomBotAdapter as LegacyWecomBotAdapter

import asyncio
import base64
import time
import traceback
import typing

import pydantic

from langbot.libs.wecom_ai_bot_api.api import WecomBotClient
from langbot.libs.wecom_ai_bot_api.wecombotevent import WecomBotEvent
from langbot.libs.wecom_ai_bot_api.ws_client import WecomBotWsClient
from langbot.pkg.platform.adapters.wecombot.api_impl import WecomBotAPIMixin
from langbot.pkg.platform.adapters.wecombot.event_converter import WecomBotEventConverter
from langbot.pkg.platform.adapters.wecombot.message_converter import WecomBotMessageConverter
from langbot.pkg.platform.adapters.wecombot.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.adapters.wecombot.interaction import (
    acknowledge_interaction,
    interaction_delivery_capabilities,
    interaction_event_from_native,
    send_interaction,
)
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError
from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionHandle,
    InteractionRequest,
    InteractionSubmission,
)


class WecomBotAdapter(WecomBotAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    bot: typing.Any = pydantic.Field(exclude=True)

    message_converter: WecomBotMessageConverter = WecomBotMessageConverter()
    event_converter: WecomBotEventConverter

    config: dict
    bot_uuid: str | None = None
    bot_name: str = ''
    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = {}
    _message_cache: dict[str, platform_events.MessageReceivedEvent] = {}
    _user_cache: dict[str, platform_entities.User] = {}
    _group_cache: dict[str, platform_entities.UserGroup] = {}
    _member_cache: dict[tuple[str, str], platform_entities.UserGroupMember] = {}
    _stream_to_monitoring_msg: dict[str, tuple[str, float]] = {}
    _business_event_ids: dict[tuple[str, str], float] = {}
    _STREAM_MAPPING_TTL: int = 600

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger):
        enable_webhook = config.get('enable-webhook', False)
        bot_name = config.get('robot_name', '')
        if not enable_webhook:
            required_keys = ['BotId', 'Secret']
            missing_keys = [key for key in required_keys if not config.get(key)]
            if missing_keys:
                raise Exception(f'WeComBot WebSocket mode missing config: {missing_keys}')
            bot = WecomBotWsClient(
                bot_id=config['BotId'],
                secret=config['Secret'],
                logger=logger,
                encoding_aes_key=config.get('EncodingAESKey', ''),
            )
        else:
            required_keys = ['Token', 'EncodingAESKey', 'Corpid']
            missing_keys = [key for key in required_keys if not config.get(key)]
            if missing_keys:
                raise Exception(f'WeComBot webhook mode missing config: {missing_keys}')
            bot = WecomBotClient(
                Token=config['Token'],
                EnCodingAESKey=config['EncodingAESKey'],
                Corpid=config['Corpid'],
                logger=logger,
                unified_mode=True,
            )

        super().__init__(
            config=config,
            logger=logger,
            bot=bot,
            bot_account_id=config.get('BotId', ''),
            bot_uuid=None,
            bot_name=bot_name,
            event_converter=WecomBotEventConverter(bot_name=bot_name),
            listeners={},
            _message_cache={},
            _user_cache={},
            _group_cache={},
            _member_cache={},
            _stream_to_monitoring_msg={},
        )
        self._register_native_handlers()

    def set_bot_uuid(self, bot_uuid: str):
        self.bot_uuid = bot_uuid

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'feedback.received',
            'wecombot.enter_chat',
            'wecombot.template_card_event',
            'platform.specific',
            'interaction.callback',
        ]

    def get_supported_apis(self) -> list[str]:
        apis = [
            'send_message',
            'reply_message',
            'get_message',
            'get_user_info',
            'get_friend_list',
            'get_group_info',
            'get_group_member_info',
            'get_group_member_list',
            'call_platform_api',
        ]
        if not self.config.get('enable-webhook', False) and hasattr(self.bot, 'send_template_card'):
            apis.extend(
                [
                    'send_interaction',
                    'update_interaction',
                    'get_interaction_capabilities',
                ]
            )
        return apis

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
                'callback_context': handle.context.get('callback_context') or {},
                'state': state,
            },
        )
        updated = InteractionHandle.model_validate(result)
        updated.context.update(handle.context)
        return updated

    @staticmethod
    def _plain_message(text: str) -> platform_message.MessageChain:
        return platform_message.MessageChain([platform_message.Plain(text=text)])

    _join_text_components = staticmethod(LegacyWecomBotAdapter._join_text_components)
    _iter_media_components = staticmethod(LegacyWecomBotAdapter._iter_media_components)

    @staticmethod
    async def _send_media(bot, req_id: str, item: dict, config: dict | None = None) -> bool:
        """Require upload and delivery acknowledgements instead of dropping attachments."""
        kind = item['type']
        payload = item.get('base64') or ''
        data = b''
        if payload:
            if payload.startswith('data:'):
                payload = payload.split(',', 1)[-1]
            try:
                data = base64.b64decode(payload, validate=False)
            except Exception as exc:
                raise ValueError(f'Invalid {kind} attachment data') from exc
        elif item.get('path'):
            with open(item['path'], 'rb') as f:
                data = f.read()

        if not data:
            raise ValueError(f'{kind} attachment has no data to upload')

        media_id = None
        delivery_kind = kind
        filename = item.get('name')
        voice_mode = (config or {}).get('voice_delivery', 'voice')

        if kind == 'voice':
            from langbot.pkg.utils import audio as audio_utils

            fmt = audio_utils.detect_audio_format(data)
            duration = audio_utils.estimate_audio_duration(data, fmt) if data else 0

            if voice_mode == 'file' or (duration and duration > 60):
                delivery_kind = 'file'
                if fmt in ('silk', 'amr') and audio_utils.is_ffmpeg_available():
                    try:
                        data = await audio_utils.transcode_audio(data, 'mp3', fmt)
                        fmt = 'mp3'
                    except Exception:
                        pass
                filename = filename or f'voice.{fmt if fmt != "unknown" else "mp3"}'
            else:
                # WeCom native voice message ONLY supports SILK or AMR format.
                # If audio is MP3/WAV/etc. (e.g. from TTS), transcode it to SILK
                # so the WeCom client can play the native voice bubble.
                if fmt != 'silk' and fmt != 'amr':
                    if audio_utils.is_silk_available() and audio_utils.is_ffmpeg_available():
                        try:
                            data = await audio_utils.transcode_audio(data, 'silk', fmt)
                            fmt = 'silk'
                        except Exception:
                            pass

                if fmt == 'silk':
                    delivery_kind = 'voice'
                    filename = filename or 'voice.silk'
                elif fmt == 'amr':
                    delivery_kind = 'voice'
                    filename = filename or 'voice.amr'
                elif fmt in ('mp3', 'wav', 'ogg', 'flac'):
                    delivery_kind = 'file'
                    filename = filename or f'voice.{fmt}'
                else:
                    delivery_kind = 'voice'
                    filename = filename or 'voice.silk'
        else:
            filename = filename or f'attachment.{kind}'

        result = await bot.upload_media(data, filename, media_type=delivery_kind)
        if isinstance(result, dict):
            media_id = result.get('media_id')
        if not media_id and delivery_kind == 'voice':
            # Fall back to uploading as audio file if voice-type upload is not accepted
            delivery_kind = 'file'
            fallback_filename = filename.rsplit('.', 1)[0] + '.mp3' if filename else 'voice.mp3'
            result = await bot.upload_media(data, fallback_filename, media_type='file')
            if isinstance(result, dict):
                media_id = result.get('media_id')
        if not media_id:
            raise RuntimeError(f'WeCom {kind} upload failed: no media ID returned')
        ack = await getattr(bot, f'reply_{delivery_kind}')(req_id, media_id)
        if ack is None or ack.get('errcode', 0) != 0:
            code = ack.get('errcode') if isinstance(ack, dict) else 'no acknowledgement'
            raise RuntimeError(f'WeCom {delivery_kind} delivery failed: {code}')
        return True

    async def send_message(
        self,
        target_type: str,
        target_id: str,
        message: platform_message.MessageChain,
    ) -> platform_events.MessageResult:
        if self.config.get('enable-webhook', False):
            raise NotSupportedError('send_message:webhook_mode')
        if target_type not in ('person', 'private', 'group'):
            raise NotSupportedError(f'send_message:{target_type}')
        items = await WecomBotMessageConverter.yiri2target(message)
        content = self._join_text_components(items)
        if list(self._iter_media_components(items)):
            raise NotSupportedError('send_message:media requires an originating message callback')
        raw = await self.bot.send_message(str(target_id), content)
        if not isinstance(raw, dict) or raw.get('errcode', 0) != 0:
            detail = raw.get('errmsg', raw.get('errcode')) if isinstance(raw, dict) else 'no acknowledgement'
            raise RuntimeError(f'WeCom message delivery failed: {detail}')
        return platform_events.MessageResult(raw={'result': raw})

    async def reply_to_event(
        self, *, context: dict, target_type: str, target_id: str, message: platform_message.MessageChain
    ) -> platform_events.MessageResult:
        """Bind Agent replies to the originating callback and its loading stream."""
        message_id = ((context.get('delivery') or {}).get('reply_target') or {}).get('message_id')
        if context.get('event_type') == 'message.received' and message_id:
            source = await self.get_message(target_type, target_id, message_id)
            return await self.reply_message(source, message)
        if context.get('event_type') == 'wecombot.enter_chat':
            data = context.get('data') or {}
            raw_event = data.get('data') or {}
            if time.time() - float(data.get('timestamp') or 0) >= 5:
                raise ValueError('WeCom welcome replies must complete within 5 seconds of entering the chat')
            items = await WecomBotMessageConverter.yiri2target(message)
            if list(self._iter_media_components(items)):
                raise NotSupportedError('welcome_reply:media')
            content = self._join_text_components(items)
            callback_id = data.get('message_id') if self.config.get('enable-webhook') else raw_event.get('req_id')
            if not callback_id:
                raise ValueError('WeCom welcome reply is missing its callback ID')
            raw = await self.bot.reply_welcome(callback_id, content)
            if raw is None:
                raise RuntimeError('WeCom welcome reply was not acknowledged')
            return platform_events.MessageResult(raw={'result': raw})
        return await self.send_message(target_type, target_id, message)

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ) -> platform_events.MessageResult:
        event = await WecomBotEventConverter.yiri2target(message_source)
        if not isinstance(event, WecomBotEvent):
            raise ValueError('WeComBot reply_message requires a WecomBotEvent source object')
        items = await WecomBotMessageConverter.yiri2target(message)
        if self.config.get('enable-webhook') and list(self._iter_media_components(items)):
            raise NotSupportedError('reply_media:webhook_mode; use WebSocket mode to deliver files')
        content = self._join_text_components(items)
        raw = None
        from .stream_text import format_stream_text

        content = format_stream_text(content)
        if not self.config.get('enable-webhook', False) and event.get('req_id'):
            if content:
                finished = await self.bot.push_stream_chunk(event.message_id, content, is_final=True)
                if not finished and content.strip(' \t\r\n\u200b\u200c\u200d\ufeff'):
                    raw = await self.bot.send_message(str(event.get('chatid') or event.get('userid') or ''), content)
            for item in self._iter_media_components(items):
                await self._send_media(self.bot, event.get('req_id'), item, self.config)
        else:
            raw = await self.bot.set_message(event.message_id, content)
        return platform_events.MessageResult(message_id=event.message_id, raw={'result': raw})

    async def reply_progress(self, message_source, message, quote_origin: bool = False):
        """Update the pending reply without closing its stream."""
        return await self.reply_message_chunk(message_source, None, message, quote_origin=quote_origin, is_final=False)

    async def reply_message_chunk(
        self,
        message_source: platform_events.MessageEvent,
        bot_message,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
        is_final: bool = False,
    ) -> dict:
        event = await WecomBotEventConverter.yiri2target(message_source)
        if not isinstance(event, WecomBotEvent):
            raise ValueError('WeComBot reply_message_chunk requires a WecomBotEvent source object')
        items = await WecomBotMessageConverter.yiri2target(message)
        if is_final and self.config.get('enable-webhook') and list(self._iter_media_components(items)):
            raise NotSupportedError('reply_media:webhook_mode; use WebSocket mode to deliver files')
        from .stream_text import format_stream_text

        content = format_stream_text(self._join_text_components(items))
        success = await self.bot.push_stream_chunk(event.message_id, content, is_final=is_final)
        if (
            not success
            and is_final
            and content.strip(' \t\r\n\u200b\u200c\u200d\ufeff')
            and not self.config.get('enable-webhook', False)
            and event.get('req_id')
        ):
            await self.bot.send_message(str(event.get('chatid') or event.get('userid') or ''), content)
        if is_final:
            if not self.config.get('enable-webhook', False) and event.get('req_id'):
                for item in self._iter_media_components(items):
                    await self._send_media(self.bot, event.get('req_id'), item, self.config)
            elif not success:
                await self.bot.set_message(event.message_id, content)
        return {'stream': success}

    async def is_stream_output_supported(self) -> bool:
        return self.config.get('enable-stream-reply', True)

    async def begin_interaction_stream(self, source_message_id: str, target: dict) -> bool:
        if self.config.get('enable-webhook', False):
            return False
        started = self.bot.begin_interaction_stream(
            source_message_id,
            str(target.get('target_type') or ''),
            str(target.get('target_id') or ''),
        )
        if not started:
            await self.logger.warning('WeCom interaction stream context unavailable; buffering final reply')
        return started

    async def reply_interaction_stream_chunk(self, *, source_message_id: str, content: str, is_final: bool) -> None:
        from .stream_text import format_stream_text

        if not await self.bot.push_interaction_stream_chunk(source_message_id, format_stream_text(content), is_final):
            raise RuntimeError('WeCom rejected the new interaction reply stream')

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

    async def handle_unified_webhook(self, bot_uuid: str, path: str, request):
        if not self.config.get('enable-webhook', False):
            return None
        return await self.bot.handle_unified_webhook(request)

    async def run_async(self):
        if not self.config.get('enable-webhook', False):
            await self.bot.connect()
            return

        async def keep_alive():
            while True:
                await asyncio.sleep(1)

        await self.logger.info('WeComBot Omni adapter running in unified webhook mode')
        await keep_alive()

    async def kill(self) -> bool:
        if not self.config.get('enable-webhook', False):
            await self.bot.disconnect()
        self._message_cache.clear()
        self._user_cache.clear()
        self._group_cache.clear()
        self._member_cache.clear()
        return True

    async def is_muted(self, group_id: int | None = None) -> bool:
        return False

    async def on_monitoring_message_created(self, query, monitoring_message_id: str):
        try:
            stream_id = query.message_event.source_platform_object.stream_id
            if stream_id:
                self._stream_to_monitoring_msg[stream_id] = (monitoring_message_id, time.time())
                self._cleanup_stream_mapping()
        except Exception as e:
            await self.logger.debug(f'Failed to map stream_id to monitoring message: {e}')

    def _register_native_handlers(self):
        self.bot.on_message('single')(self._handle_native_event)
        self.bot.on_message('group')(self._handle_native_event)
        if hasattr(self.bot, 'on_feedback'):
            self.bot.on_feedback()(self._handle_feedback)
        if hasattr(self.bot, 'on_message'):
            self.bot.on_message('event')(self._handle_native_event)
            self.bot.on_message('template_card_event')(self._handle_interaction_event)

    async def _handle_interaction_event(self, event: WecomBotEvent):
        try:
            interaction_event = interaction_event_from_native(event)
            if interaction_event is not None:
                await self._dispatch_eba_event(interaction_event)
            else:
                await self._handle_native_event(event)
        except Exception:
            await self.logger.error(f'Error in WeComBot interaction callback: {traceback.format_exc()}')

    async def _handle_native_event(self, event: WecomBotEvent):
        key = None
        try:
            if platform_events.FriendMessage in self.listeners or platform_events.GroupMessage in self.listeners:
                legacy_event = await self.event_converter.target2legacy(event)
                if legacy_event and type(legacy_event) in self.listeners:
                    await self.listeners[type(legacy_event)](legacy_event, self)

            eba_event = await self.event_converter.target2yiri(event)
            if eba_event:
                if eba_event.type in {'wecombot.enter_chat', 'wecombot.template_card_event'}:
                    message_id = eba_event.message_id
                    now = time.monotonic()
                    self._business_event_ids = {
                        key: seen for key, seen in self._business_event_ids.items() if now - seen < 600
                    }
                    key = (eba_event.type, message_id)
                    if message_id and key in self._business_event_ids:
                        return
                    if message_id:
                        self._business_event_ids[key] = now
                        if len(self._business_event_ids) > 2048:
                            self._business_event_ids.pop(next(iter(self._business_event_ids)))
                self._cache_event(eba_event)
                await self._dispatch_eba_event(eba_event)
        except Exception:
            if key is not None:
                self._business_event_ids.pop(key, None)
            await self.logger.error(f'Error in wecombot native event: {traceback.format_exc()}')

    async def _handle_feedback(self, **kwargs):
        try:
            event = WecomBotEventConverter.feedback_to_eba(**kwargs)
            if event.stream_id and event.stream_id in self._stream_to_monitoring_msg:
                monitoring_msg_id, _ = self._stream_to_monitoring_msg[event.stream_id]
                event.stream_id = monitoring_msg_id
            await self._dispatch_eba_event(event)
        except Exception:
            await self.logger.error(f'Error in wecombot feedback event: {traceback.format_exc()}')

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
            self._member_cache[(str(event.group.id), str(event.sender.id))] = platform_entities.UserGroupMember(
                user=event.sender,
                group_id=event.group.id,
                role=platform_entities.MemberRole.MEMBER,
                display_name=event.sender.nickname,
            )
        for cache in (
            self._message_cache,
            self._user_cache,
            self._group_cache,
            self._member_cache,
        ):
            while len(cache) > 4096:
                cache.pop(next(iter(cache)), None)

    def _cleanup_stream_mapping(self):
        now = time.time()
        expired = [
            key for key, (_, ts) in self._stream_to_monitoring_msg.items() if now - ts > self._STREAM_MAPPING_TTL
        ]
        for key in expired:
            del self._stream_to_monitoring_msg[key]
