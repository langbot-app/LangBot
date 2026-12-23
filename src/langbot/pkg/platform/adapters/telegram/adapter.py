"""Telegram adapter main class (EBA version).

Inherits AbstractPlatformAdapter, integrating all modules.
Preserves all existing functionality (messaging, streaming output, markdown card, forum topics, etc.).
"""

from __future__ import annotations

import asyncio
import datetime
import typing
import traceback

import telegram
import telegram.ext
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    filters,
)
import telegramify_markdown
import pydantic

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.platform.events as platform_events
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger

from langbot.pkg.platform.adapters.telegram.message_converter import TelegramMessageConverter
from langbot.pkg.platform.adapters.telegram.event_converter import TelegramEventConverter, LegacyEventConverter
from langbot.pkg.platform.adapters.telegram.api_impl import TelegramAPIMixin
from langbot.pkg.platform.adapters.telegram.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.telegram_topics import telegram_message, topic_thread_id
from langbot.pkg.platform.adapters.telegram.interaction import (
    interaction_delivery_capabilities,
    interaction_event_from_update,
    parse_interaction_callback,
    send_interaction,
)
from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionHandle,
    InteractionRequest,
    InteractionSubmission,
)


def _is_message_too_long(exc: Exception) -> bool:
    # sendMessage reports "Message is too long"; other methods report MESSAGE_TOO_LONG.
    text = str(exc).lower()
    return 'message is too long' in text or 'message_too_long' in text


class TelegramAdapter(TelegramAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    """Telegram adapter (EBA version)."""

    _command_sync: typing.Any = pydantic.PrivateAttr(default=None)

    @staticmethod
    def command_registration_capability():
        from ...command_registration import TELEGRAM_COMMANDS

        return TELEGRAM_COMMANDS

    def configure_platform_commands(self, prefix, callback):
        self._command_sync = callback

    async def sync_platform_commands(self, specs):
        for locale, commands in specs.items():
            await self.bot.set_my_commands(
                [telegram.BotCommand(command=item['name'], description=item['description']) for item in commands],
                scope=telegram.BotCommandScopeDefault(),
                language_code=locale,
            )
        return {'success': True}

    bot: telegram.Bot = pydantic.Field(exclude=True)
    application: telegram.ext.Application = pydantic.Field(exclude=True)

    message_converter: TelegramMessageConverter = TelegramMessageConverter()
    event_converter: TelegramEventConverter = TelegramEventConverter()
    legacy_event_converter: LegacyEventConverter = LegacyEventConverter()

    config: dict

    msg_stream_id: dict
    """Stream message ID map. Key: stream message ID, value: first message source ID."""

    seq: int
    """Sequence number for message ordering."""

    listeners: typing.Dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = {}

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger):
        async def telegram_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if (
                not update.message
                and not update.edited_message
                and not update.chat_member
                and not update.my_chat_member
                and not update.callback_query
                and not update.message_reaction
            ):
                return

            # Skip messages from the bot itself
            if update.message and update.message.from_user and update.message.from_user.is_bot:
                return

            try:
                if update.callback_query:
                    try:
                        interaction_callback = parse_interaction_callback(update.callback_query.data)
                    except ValueError:
                        await update.callback_query.answer(text='Invalid or expired action', show_alert=True)
                        await self.logger.warning('Rejected malformed Telegram interaction callback')
                        return
                    if interaction_callback is not None:
                        await update.callback_query.answer()
                        event = interaction_event_from_update(update, interaction_callback)
                        await self._dispatch_eba_event(event)
                        try:
                            await update.callback_query.edit_message_reply_markup(reply_markup=None)
                        except Exception:
                            await self.logger.warning('Failed to clear Telegram interaction buttons')
                        return

                # Legacy event type callbacks (compat with existing botmgr FriendMessage / GroupMessage listeners)
                if update.message and (
                    platform_events.FriendMessage in self.listeners or platform_events.GroupMessage in self.listeners
                ):
                    legacy_event = await self.legacy_event_converter.target2yiri(update, self.bot, self.bot_account_id)
                    if legacy_event and type(legacy_event) in self.listeners:
                        await self.listeners[type(legacy_event)](legacy_event, self)

                eba_event = await self.event_converter.target2yiri(update, self.bot, self.bot_account_id)
                if eba_event:
                    await self._dispatch_eba_event(eba_event)

            except Exception:
                await self.logger.error(f'Error in telegram callback: {traceback.format_exc()}')

        application = ApplicationBuilder().token(config['token']).build()
        bot = application.bot

        # Register handler for all common update types
        application.add_handler(
            MessageHandler(
                filters.TEXT | (filters.COMMAND) | filters.PHOTO | filters.VOICE | filters.Document.ALL,
                telegram_callback,
            )
        )
        # Register edited message handler
        application.add_handler(
            MessageHandler(
                filters.UpdateType.EDITED_MESSAGE,
                telegram_callback,
            )
        )
        application.add_handler(
            ChatMemberHandler(
                telegram_callback,
                ChatMemberHandler.CHAT_MEMBER,
            )
        )
        application.add_handler(
            ChatMemberHandler(
                telegram_callback,
                ChatMemberHandler.MY_CHAT_MEMBER,
            )
        )
        application.add_handler(CallbackQueryHandler(telegram_callback))
        application.add_handler(
            MessageReactionHandler(
                telegram_callback,
                message_reaction_types=MessageReactionHandler.MESSAGE_REACTION,
            )
        )

        super().__init__(
            config=config,
            logger=logger,
            msg_stream_id={},
            seq=1,
            bot=bot,
            application=application,
            bot_account_id='',
            listeners={},
        )

    # ---- Capability Declaration ----

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'message.edited',
            'message.reaction',
            'group.member_joined',
            'group.member_left',
            'group.member_banned',
            'bot.invited_to_group',
            'bot.removed_from_group',
            'bot.muted',
            'bot.unmuted',
            'platform.specific',
            'interaction.callback',
        ]

    def get_supported_apis(self) -> list[str]:
        return [
            'send_message',
            'reply_message',
            'edit_message',
            'delete_message',
            'forward_message',
            'get_group_info',
            'get_group_member_list',
            'get_group_member_info',
            'get_user_info',
            'get_file_url',
            'mute_member',
            'unmute_member',
            'kick_member',
            'leave_group',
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
            self.bot,
            {
                'request': request.model_dump(mode='json'),
                'callback_token': callback_token,
                'reply_target': {'target_type': target_type, 'target_id': target_id, 'message_id': reply_to},
            },
        )
        handle = InteractionHandle.model_validate(result)
        handle.context['request'] = request.model_dump(mode='json')
        handle.context['target_id'] = target_id
        return handle

    async def update_interaction(
        self,
        handle: InteractionHandle,
        state: str,
        submission: InteractionSubmission | None = None,
    ) -> InteractionHandle:
        del submission
        target_id = str(handle.context['target_id']).split('#', 1)[0]
        request = handle.context['request']
        label = {'submitted': 'Submitted', 'expired': 'Expired', 'cancelled': 'Cancelled'}[state]
        await self.bot.edit_message_text(
            chat_id=int(target_id) if target_id.lstrip('-').isdigit() else target_id,
            message_id=handle.message_id,
            text=f'{request["title"]}\n\n{label}',
            reply_markup=None,
        )
        return handle

    # ---- Message Send / Reply (preserving original logic) ----

    async def send_message(self, target_type: str, target_id: str, message: platform_message.MessageChain):
        return await self._send_to_target(target_id, message)

    async def reply_to_event(
        self, *, context: dict, target_type: str, target_id: str, message: platform_message.MessageChain
    ) -> platform_events.MessageResult:
        if 'quote_origin' not in context:
            return await self.send_message(target_type, target_id, message)
        target = (context.get('delivery') or {}).get('reply_target') or {}
        quote_origin = context.get('quote_origin', False)
        if not isinstance(quote_origin, bool):
            raise ValueError('quote_origin must be a boolean')
        message_id = target.get('message_id') if quote_origin else None
        if quote_origin and not message_id:
            raise ValueError('The original Telegram message ID is required to quote a recovered reply')
        return await self._send_to_target(
            str(target.get('target_id') or target_id),
            message,
            reply_to_message_id=int(message_id) if message_id is not None else None,
        )

    async def _send_to_target(
        self, target_id: str, message: platform_message.MessageChain, *, reply_to_message_id: int | None = None
    ) -> platform_events.MessageResult:
        components = await TelegramMessageConverter.yiri2target(message, self.bot)

        chat_id_str, _, thread_id_str = str(target_id).partition('#')
        chat_id: int | str = int(chat_id_str) if chat_id_str.lstrip('-').isdigit() else chat_id_str
        message_thread_id = int(thread_id_str) if thread_id_str and thread_id_str.isdigit() else None

        sent_messages = []
        for component in components:
            component_type = component.get('type')
            args = {'chat_id': chat_id}
            if message_thread_id is not None:
                args['message_thread_id'] = message_thread_id
            if reply_to_message_id is not None:
                args['reply_to_message_id'] = reply_to_message_id

            if component_type == 'text':
                if self.config.get('markdown_card', False):
                    args['parse_mode'] = 'MarkdownV2'
                sent_messages.extend(await self._send_text(args, component.get('text', '')))
            elif component_type == 'photo':
                photo = component.get('photo')
                if photo is None:
                    continue
                sent_messages.append(await self._send_photo_or_document(photo, args))
            elif component_type == 'document':
                doc = component.get('document')
                if doc is None:
                    continue
                filename = component.get('filename', 'file')
                args['document'] = telegram.InputFile(doc, filename=filename)
                sent_messages.append(await self.bot.send_document(**args))
            elif component_type == 'voice':
                voice = component.get('voice')
                if voice is None:
                    continue
                args['voice'] = telegram.InputFile(voice, filename='voice.ogg')
                if component.get('duration'):
                    args['duration'] = component['duration']
                sent_messages.append(await self.bot.send_voice(**args))

        return platform_events.MessageResult(
            message_id=sent_messages[-1].message_id if sent_messages else None,
            raw={'message_ids': [sent.message_id for sent in sent_messages]},
        )

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ):
        assert isinstance(message_source.source_platform_object, Update)
        components = await TelegramMessageConverter.yiri2target(message, self.bot)
        incoming = telegram_message(message_source.source_platform_object)
        thread_id = topic_thread_id(incoming)

        sent_messages = []
        for component in components:
            component_type = component.get('type')
            args = {
                'chat_id': message_source.source_platform_object.effective_chat.id,
            }

            if thread_id is not None:
                args['message_thread_id'] = thread_id

            if quote_origin and incoming is not None:
                args['reply_to_message_id'] = incoming.id

            if component_type == 'text':
                if self.config.get('markdown_card', False):
                    args['parse_mode'] = 'MarkdownV2'
                sent_messages.extend(await self._send_text(args, component['text']))
            elif component_type == 'photo':
                photo = component.get('photo')
                if photo is None:
                    continue
                sent_messages.append(await self._send_photo_or_document(photo, args))
            elif component_type == 'document':
                doc = component.get('document')
                if doc is None:
                    continue
                filename = component.get('filename', 'file')
                args['document'] = telegram.InputFile(doc, filename=filename)
                sent_messages.append(await self.bot.send_document(**args))
            elif component_type == 'voice':
                voice = component.get('voice')
                if voice is None:
                    continue
                args['voice'] = telegram.InputFile(voice, filename='voice.ogg')
                if component.get('duration'):
                    args['duration'] = component['duration']
                sent_messages.append(await self.bot.send_voice(**args))

        return platform_events.MessageResult(
            message_id=sent_messages[-1].message_id if sent_messages else None,
            raw={'message_ids': [sent.message_id for sent in sent_messages]},
        )

    async def _send_text(self, args: dict, text: str) -> list[telegram.Message]:
        """Send text, splitting it only when Telegram rejects it as too long."""
        try:
            return [await self.bot.send_message(**{**args, 'text': self._process_markdown(text)})]
        except telegram.error.BadRequest as exc:
            if len(text) < 2 or not _is_message_too_long(exc):
                raise
        # Telegram counts UTF-16 units after formatting, so halve instead of assuming a source length.
        middle = len(text) // 2
        cut = text.rfind('\n', middle // 2, middle + 1) + 1 or middle
        sent = []
        for part in (text[:cut], text[cut:]):
            if part.strip():
                sent.extend(await self._send_text(args, part))
                args = {key: value for key, value in args.items() if key != 'reply_to_message_id'}
        return sent

    async def _send_photo_or_document(self, photo: bytes, args: dict):
        try:
            return await self.bot.send_photo(photo=telegram.InputFile(photo), **args)
        except telegram.error.BadRequest as exc:
            if 'image_process_failed' not in str(exc).lower() and 'photo_invalid_dimensions' not in str(exc).lower():
                raise
            # Preserve rejected image bytes without retrying already-sent parts.
            await self.logger.warning('Telegram rejected photo encoding; sending the image as a document')
            return await self.bot.send_document(document=telegram.InputFile(photo, filename='image'), **args)

    # ---- Streaming Output (preserving original logic) ----

    def _process_markdown(self, text: str) -> str:
        if self.config.get('markdown_card', False):
            return telegramify_markdown.markdownify(content=text)
        return text

    def _build_message_args(self, chat_id: int, text: str, message_thread_id: int = None, **extra_args) -> dict:
        args = {'chat_id': chat_id, 'text': self._process_markdown(text), **extra_args}
        if message_thread_id:
            args['message_thread_id'] = message_thread_id
        if self.config.get('markdown_card', False):
            args['parse_mode'] = 'MarkdownV2'
        return args

    _MAX_STREAM_STATES: typing.ClassVar[int] = 1000
    _MAX_FLOOD_RETRIES: typing.ClassVar[int] = 3
    _MAX_FLOOD_WAIT_SECONDS: typing.ClassVar[int] = 60

    async def _edit_stream_text(self, args: dict, *, is_final: bool) -> None:
        """Edit a streamed message, waiting out flood control for the final text.

        Flood limits are shared by every chat of the bot. A skipped intermediate
        edit is repaired by the next one, but a failed final edit would leave a
        partial message behind and make the pipeline send the answer again.
        """
        remaining = self._MAX_FLOOD_WAIT_SECONDS
        for attempt in range(self._MAX_FLOOD_RETRIES + 1):
            try:
                await self.bot.edit_message_text(**args)
                return
            except telegram.error.RetryAfter as exc:
                if not is_final:
                    return
                delay = exc.retry_after
                if isinstance(delay, datetime.timedelta):
                    delay = delay.total_seconds()
                if attempt == self._MAX_FLOOD_RETRIES or delay > remaining:
                    raise
                remaining -= delay
                await asyncio.sleep(delay)

    async def _delete_group_stream_message(self, chat_mode: str, chat_id: int, stream_id: int | None):
        if chat_mode == 'private' or stream_id is None:
            return
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=stream_id)
        except telegram.error.TelegramError:
            pass

    def _cap_stream_states(self) -> None:
        while len(self.msg_stream_id) > self._MAX_STREAM_STATES:
            self.msg_stream_id.pop(next(iter(self.msg_stream_id)), None)

    @staticmethod
    def _is_form_placeholder_chunk(text: str) -> bool:
        """Return True for invisible placeholder chunks used to carry forms."""

        if not text:
            return True

        cleaned = text.replace('\u200b', '').replace('\u200c', '').replace('\u200d', '').replace('\ufeff', '').strip()
        return cleaned == ''

    async def create_message_card(self, message_id, event):
        assert isinstance(event.source_platform_object, Update)
        update = event.source_platform_object
        chat_id = update.effective_chat.id
        effective_message = telegram_message(update)
        message_thread_id = topic_thread_id(effective_message)

        args = self._build_message_args(chat_id, 'Thinking...', message_thread_id)
        send_msg = await self.bot.send_message(**args)
        self.msg_stream_id[message_id] = ('message', send_msg.message_id, False)
        self._cap_stream_states()

        return True

    async def reply_message_chunk(
        self,
        message_source: platform_events.MessageEvent,
        bot_message,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
        is_final: bool = False,
    ):
        message_id = bot_message.resp_message_id
        msg_seq = bot_message.msg_sequence
        assert isinstance(message_source.source_platform_object, Update)
        update = message_source.source_platform_object
        chat_id = update.effective_chat.id
        effective_message = telegram_message(update)
        message_thread_id = topic_thread_id(effective_message)

        if message_id not in self.msg_stream_id:
            return

        # Media cannot be edited into a text stream. Deliver terminal attachments
        # through the regular reply path, including attachment-only completions.
        if is_final and not bot_message.tool_calls:
            attachments = platform_message.MessageChain(
                [
                    part
                    for part in message
                    if isinstance(part, (platform_message.Image, platform_message.File, platform_message.Voice))
                ]
            )
            if attachments:
                await self.reply_message(message_source, attachments, quote_origin=quote_origin)

        stream_state = self.msg_stream_id[message_id]
        chat_mode, stream_id = stream_state[:2]
        has_visible_content = len(stream_state) > 2 and stream_state[2]
        components = await TelegramMessageConverter.yiri2target(message, self.bot)

        if not components or components[0]['type'] != 'text':
            if is_final and bot_message.tool_calls is None:
                if not has_visible_content:
                    await self._delete_group_stream_message(chat_mode, chat_id, stream_id)
                self.msg_stream_id.pop(message_id)
            return

        content = components[0]['text']
        if self._is_form_placeholder_chunk(content):
            if is_final and bot_message.tool_calls is None and not has_visible_content:
                await self._delete_group_stream_message(chat_mode, chat_id, stream_id)
                self.msg_stream_id.pop(message_id, None)
            return

        if chat_mode == 'private':
            # Streaming via draft (ephemeral preview in the chat input area)
            if (msg_seq - 1) % 8 == 0 or is_final:
                args = self._build_message_args(chat_id, content, message_thread_id, draft_id=stream_id)
                try:
                    await self.bot.send_message_draft(**args)
                except telegram.error.BadRequest as exc:
                    if _is_message_too_long(exc):
                        args['text'] = self._process_markdown(content[:4000] + '\n\n… (truncated)')
                        try:
                            await self.bot.send_message_draft(**args)
                        except telegram.error.RetryAfter:
                            pass
                    else:
                        pass  # Ignore other draft errors (cosmetic)
                self.msg_stream_id[message_id] = (chat_mode, stream_id, True)
            if is_final and bot_message.tool_calls is None:
                # Finalise: send the real message, discard the draft
                args = self._build_message_args(chat_id, content, message_thread_id)
                if quote_origin and effective_message:
                    args['reply_to_message_id'] = effective_message.id
                await self._send_text(args, content)
                self.msg_stream_id.pop(message_id)
        else:
            # Streaming via edit_message_text (persistent message)
            if stream_id is None:
                args = self._build_message_args(chat_id, content, message_thread_id)
                try:
                    send_msg = await self.bot.send_message(**args)
                except telegram.error.BadRequest as exc:
                    if _is_message_too_long(exc):
                        args['text'] = self._process_markdown(content[:4000] + '\n\n… (truncated)')
                        send_msg = await self.bot.send_message(**args)
                    else:
                        raise
                self.msg_stream_id[message_id] = (chat_mode, send_msg.message_id, True)
                if is_final and bot_message.tool_calls is None:
                    self.msg_stream_id.pop(message_id, None)
                return

            if not has_visible_content or (msg_seq - 1) % 8 == 0 or is_final:
                args = {
                    'message_id': stream_id,
                    'chat_id': chat_id,
                    'text': self._process_markdown(content),
                }
                if self.config.get('markdown_card', False):
                    args['parse_mode'] = 'MarkdownV2'
                try:
                    await self._edit_stream_text(args, is_final=is_final)
                except telegram.error.BadRequest as exc:
                    if _is_message_too_long(exc):
                        args['text'] = self._process_markdown(content[:4000] + '\n\n… (truncated)')
                        await self._edit_stream_text(args, is_final=is_final)
                    elif 'Message is not modified' in str(exc):
                        # The message already shows this exact content (e.g. the
                        # final chunk repeats the last edit); nothing to deliver.
                        pass
                    else:
                        raise
                self.msg_stream_id[message_id] = (chat_mode, stream_id, True)

            if is_final and bot_message.tool_calls is None:
                self.msg_stream_id.pop(message_id)

    # ---- Forum topics and channel comments ----

    def get_launcher_id(self, event: platform_events.MessageEvent) -> str | None:
        if not isinstance(event.source_platform_object, Update):
            return None

        thread_id = topic_thread_id(telegram_message(event.source_platform_object))
        if thread_id is not None:
            if isinstance(event, platform_events.GroupMessage):
                return f'{event.group.id}#{thread_id}'
            if isinstance(event, platform_events.FriendMessage):
                return f'{event.sender.id}#{thread_id}'

        return None

    # ---- Stream Output Support Check ----

    async def is_stream_output_supported(self) -> bool:
        is_stream = False
        if self.config.get('enable-stream-reply', None):
            is_stream = True
        return is_stream

    async def is_muted(self, group_id: int) -> bool:
        return False

    # ---- Event Listeners ----

    async def _dispatch_eba_event(self, event: platform_events.EBAEvent):
        """Dispatch once, preferring the most specific registered listener."""
        for event_type in (type(event), platform_events.EBAEvent, platform_events.Event):
            callback = self.listeners.get(event_type)
            if callback:
                await callback(event, self)
                return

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
        self.listeners.pop(event_type, None)

    # ---- Pass-through API ----

    async def call_platform_api(
        self,
        action: str,
        params: dict = {},
    ) -> dict:
        """Call a Telegram-specific platform API."""
        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

            raise NotSupportedError(f'call_platform_api:{action}')
        return await handler(self.bot, params)

    # ---- Lifecycle ----

    async def run_async(self):
        await self.application.initialize()
        self.bot_account_id = (await self.bot.get_me()).username
        await self.application.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        await self.application.start()
        if self._command_sync is not None:
            await self._command_sync()
        await self.logger.info('Telegram adapter running')

    async def kill(self) -> bool:
        if self.application.running:
            await self.application.stop()
            if self.application.updater:
                await self.application.updater.stop()
            await self.logger.info('Telegram adapter stopped')
        await self.application.shutdown()
        self.msg_stream_id.clear()
        return True
