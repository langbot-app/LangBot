from __future__ import annotations

import collections
import os
import time
import traceback
import typing

import discord
import pydantic
from langbot.pkg.i18n import t

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger
from langbot.pkg.platform.adapters.discord.api_impl import DiscordAPIMixin
from langbot.pkg.platform.adapters.discord.event_converter import DiscordEventConverter
from langbot.pkg.platform.adapters.discord.message_converter import DiscordMessageConverter
from langbot.pkg.platform.adapters.discord.message_split import send_split, split_discord_text
from langbot.pkg.platform.adapters.discord.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.adapters.discord.interaction import (
    interaction_delivery_capabilities,
    interaction_event_from_component,
    parse_interaction_custom_id,
    send_interaction,
)
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionHandle,
    InteractionRequest,
    InteractionSubmission,
)
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities


class DiscordAdapter(DiscordAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    _command_sync: typing.Any = pydantic.PrivateAttr(default=None)
    _command_prefix: str = pydantic.PrivateAttr(default='/')

    @staticmethod
    def command_registration_capability():
        from ...command_registration import DISCORD_COMMANDS

        return DISCORD_COMMANDS

    def configure_platform_commands(self, prefix, callback):
        self._command_prefix = prefix
        self._command_sync = callback

    async def sync_platform_commands(self, specs):
        payload = []
        for item in specs.get('', []):
            localized = {
                locale: next(command['description'] for command in commands if command['name'] == item['name'])
                for locale, commands in specs.items()
                if locale and any(command['name'] == item['name'] for command in commands)
            }
            payload.append(
                {
                    'type': 1,
                    'name': item['name'],
                    'description': item['description'],
                    'description_localizations': localized,
                    'options': [{'type': 3, 'name': 'args', 'description': t('Command arguments'), 'required': False}],
                }
            )
        await self.bot.http.bulk_upsert_global_commands(int(self.config['client_id']), payload=payload)
        return {'success': True}

    async def _receive_platform_command(self, interaction):
        from ...command_registration import PlatformCommandEvent

        if (
            interaction.type != discord.InteractionType.application_command
            or (interaction.data or {}).get('type', 1) != 1
        ):
            return
        await interaction.response.defer(thinking=True)
        data = interaction.data or {}
        name = data['name']
        args = next(
            (str(option.get('value', '')) for option in data.get('options', []) if option['name'] == 'args'), ''
        )
        event = PlatformCommandEvent(
            command_name=name,
            command_args=args,
            message_id=str(interaction.id),
            message_chain=platform_message.MessageChain(
                [platform_message.Plain(text=f'{self._command_prefix}{name} {args}'.rstrip())]
            ),
            sender=platform_entities.User(id=str(interaction.user.id), nickname=interaction.user.name),
            chat_type=platform_entities.ChatType.GROUP if interaction.guild_id else platform_entities.ChatType.PRIVATE,
            chat_id=str(interaction.channel_id),
            timestamp=interaction.created_at.timestamp(),
            source_platform_object=interaction,
        )
        if interaction.guild_id:
            event.group = platform_entities.UserGroup(
                id=str(interaction.channel_id), name=getattr(interaction.channel, 'name', '')
            )
        await self._dispatch_eba_event(event)

    bot: discord.Client = pydantic.Field(exclude=True)

    message_converter: DiscordMessageConverter = DiscordMessageConverter()
    event_converter: DiscordEventConverter = DiscordEventConverter()

    _stream_buffer: dict = pydantic.PrivateAttr(default_factory=dict)
    _STREAM_EDIT_INTERVAL: typing.ClassVar[int] = 8
    # Guild conversations are keyed by guild id, so interaction replies resolve
    # their channel from the message they answer.
    _message_channels: collections.OrderedDict = pydantic.PrivateAttr(default_factory=collections.OrderedDict)
    # Callbacks must report the conversation the card was sent for, which may be
    # a guild rather than the channel the button lives in.
    _interaction_targets: collections.OrderedDict = pydantic.PrivateAttr(default_factory=collections.OrderedDict)
    _MESSAGE_CHANNEL_LIMIT: typing.ClassVar[int] = 1024
    config: dict
    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = {}

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger):
        adapter_self = self

        class LangBotDiscordClient(discord.Client):
            async def on_ready(self: discord.Client):
                adapter_self.bot_account_id = str(self.user.id) if self.user else ''
                await adapter_self.logger.info(f'Discord adapter running as {self.user}')
                if adapter_self._command_sync is not None:
                    await adapter_self._command_sync()

            async def on_message(self: discord.Client, message: discord.Message):
                if self.user and message.author.id == self.user.id:
                    return
                if message.author.bot:
                    return
                adapter_self._remember_message_channel(message)
                try:
                    if (
                        platform_events.FriendMessage in adapter_self.listeners
                        or platform_events.GroupMessage in adapter_self.listeners
                    ):
                        legacy_event = await adapter_self.event_converter.target2legacy(message)
                        callback = adapter_self.listeners.get(type(legacy_event))
                        if callback:
                            await callback(legacy_event, adapter_self)

                    eba_event = await adapter_self.event_converter.target2yiri(
                        message, self.user.id if self.user else None
                    )
                    if eba_event:
                        await adapter_self._dispatch_eba_event(eba_event)
                except Exception:
                    await adapter_self.logger.error(f'Error in discord on_message: {traceback.format_exc()}')

            async def on_interaction(self: discord.Client, interaction: discord.Interaction):
                if interaction.type == discord.InteractionType.application_command:
                    await adapter_self._receive_platform_command(interaction)
                    return
                custom_id = (interaction.data or {}).get('custom_id') if isinstance(interaction.data, dict) else None
                try:
                    parsed = parse_interaction_custom_id(custom_id)
                except ValueError:
                    if not interaction.response.is_done():
                        await interaction.response.send_message('Invalid or expired action', ephemeral=True)
                    return
                if parsed is None:
                    return
                if not interaction.response.is_done():
                    await interaction.response.defer()
                try:
                    conversation = adapter_self._interaction_targets.get(
                        str(interaction.message.id) if interaction.message is not None else ''
                    )
                    await adapter_self._dispatch_eba_event(
                        interaction_event_from_component(interaction, parsed, conversation)
                    )
                    if interaction.message is not None:
                        await interaction.message.edit(view=None)
                except Exception:
                    await adapter_self.logger.error(f'Error in Discord interaction callback: {traceback.format_exc()}')

            async def on_message_edit(self: discord.Client, before: discord.Message, after: discord.Message):
                if after.author.bot:
                    return
                await adapter_self._dispatch_gateway_tuple(
                    'message_edit', (before, after), self.user.id if self.user else None
                )

            async def on_raw_message_edit(self: discord.Client, payload: discord.RawMessageUpdateEvent):
                # Cached edits are handled above. Ignore embed-only updates, which
                # Discord also emits after resolving previews.
                if payload.cached_message is not None or not {'content', 'attachments'} & payload.data.keys():
                    return
                if payload.data.get('author', {}).get('bot'):
                    return
                try:
                    channel = await adapter_self._get_channel(payload.channel_id)
                    after = await channel.fetch_message(payload.message_id)
                except discord.HTTPException:
                    await adapter_self.logger.warning('Unable to fetch edited Discord message')
                    return
                if not after.author.bot:
                    await adapter_self._dispatch_gateway_tuple(
                        'message_edit', (None, after), self.user.id if self.user else None
                    )

            async def on_raw_message_delete(self: discord.Client, payload: discord.RawMessageDeleteEvent):
                # Raw callbacks also fire for cached messages. Dispatch only once,
                # retaining the cached payload when Discord supplies one.
                cached = getattr(payload, 'cached_message', None)
                await adapter_self._dispatch_gateway_tuple(
                    'message_delete' if cached is not None else 'raw_message_delete',
                    cached if cached is not None else payload,
                    self.user.id if self.user else None,
                )

            async def on_raw_reaction_add(self: discord.Client, payload: discord.RawReactionActionEvent):
                if self.user and payload.user_id == self.user.id:
                    return
                await adapter_self._dispatch_gateway_tuple(
                    'raw_reaction_add',
                    payload,
                    self.user.id if self.user else None,
                )

            async def on_raw_reaction_remove(self: discord.Client, payload: discord.RawReactionActionEvent):
                if self.user and payload.user_id == self.user.id:
                    return
                await adapter_self._dispatch_gateway_tuple(
                    'raw_reaction_remove',
                    payload,
                    self.user.id if self.user else None,
                )

            async def on_member_join(self: discord.Client, member: discord.Member):
                await adapter_self._dispatch_gateway_tuple('member_join', member, self.user.id if self.user else None)

            async def on_member_remove(self: discord.Client, member: discord.Member):
                await adapter_self._dispatch_gateway_tuple('member_remove', member, self.user.id if self.user else None)

            async def on_guild_join(self: discord.Client, guild: discord.Guild):
                await adapter_self._dispatch_gateway_tuple('guild_join', guild, self.user.id if self.user else None)

            async def on_guild_remove(self: discord.Client, guild: discord.Guild):
                await adapter_self._dispatch_gateway_tuple('guild_remove', guild, self.user.id if self.user else None)

        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.reactions = True

        args = {}
        if os.getenv('http_proxy'):
            args['proxy'] = os.getenv('http_proxy')
        bot = LangBotDiscordClient(intents=intents, **args)

        super().__init__(
            config=config,
            logger=logger,
            bot_account_id=config.get('client_id', ''),
            listeners={},
            bot=bot,
        )

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'message.edited',
            'message.deleted',
            'message.reaction',
            'group.member_joined',
            'group.member_left',
            'bot.invited_to_group',
            'bot.removed_from_group',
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
            self,
            {
                'request': request.model_dump(mode='json'),
                'callback_token': callback_token,
                'reply_target': {'target_type': target_type, 'target_id': target_id, 'message_id': reply_to},
            },
        )
        handle = InteractionHandle.model_validate(result)
        handle.context['request'] = request.model_dump(mode='json')
        handle.context['target_id'] = target_id
        self._remember(self._interaction_targets, str(handle.message_id), (target_type, str(target_id)))
        return handle

    def _remember_message_channel(self, message: discord.Message) -> None:
        self._remember(self._message_channels, str(message.id), message.channel.id)

    def _remember(self, cache: collections.OrderedDict, key: str, value: typing.Any) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > self._MESSAGE_CHANNEL_LIMIT:
            cache.popitem(last=False)

    async def _resolve_interaction_channel(
        self, target_type: str, target_id: str, reply_to: str | None
    ) -> discord.abc.Messageable:
        channel_id = self._message_channels.get(str(reply_to)) if reply_to is not None else None
        if channel_id is not None:
            return await self._get_channel(channel_id)
        guild = self.bot.get_guild(int(target_id)) if target_type == 'group' else None
        if guild is not None:
            # Match send_message: without an originating message, use the system channel.
            if guild.system_channel is None:
                raise ValueError('Discord guild has no system channel configured for interactions')
            return guild.system_channel
        return await self._get_channel(target_id)

    async def update_interaction(
        self,
        handle: InteractionHandle,
        state: str,
        submission: InteractionSubmission | None = None,
    ) -> InteractionHandle:
        del submission
        channel = await self._get_channel(str(handle.context.get('channel_id') or handle.context['target_id']))
        message = await channel.fetch_message(int(handle.message_id))
        label = {'submitted': 'Submitted', 'expired': 'Expired', 'cancelled': 'Cancelled'}[state]
        title = str(handle.context['request']['title'])[:1900]
        await message.edit(content=f'{title}\n\n{label}', view=None)
        return handle

    async def send_message(self, target_type: str, target_id: str, message: platform_message.MessageChain):
        content, files = await self.message_converter.yiri2target(message)
        guild = self.bot.get_guild(int(target_id)) if target_type == 'group' else None
        if guild is not None:
            # Guild-level events have no originating channel. Use only the
            # server's explicitly configured system channel for their replies.
            channel = guild.system_channel
            if channel is None:
                raise ValueError('Discord guild has no system channel configured for event replies')
        else:
            channel = await self._get_channel(target_id)
        sent = await send_split(channel.send, content, files=files)
        return self._message_result(sent)

    @staticmethod
    def _message_result(sent: list) -> platform_events.MessageResult:
        # The first message carries the reply reference; expose every ID of a split reply.
        raw = {'message_id': sent[0].id}
        if len(sent) > 1:
            raw['message_ids'] = [message.id for message in sent]
        return platform_events.MessageResult(message_id=sent[0].id, raw=raw)

    async def reply_to_event(
        self, *, context: dict, target_type: str, target_id: str, message: platform_message.MessageChain
    ) -> platform_events.MessageResult:
        if 'quote_origin' not in context:
            return await self.send_message(target_type, target_id, message)
        quote_origin = context['quote_origin']
        if not isinstance(quote_origin, bool):
            raise ValueError('quote_origin must be a boolean')
        target = (context.get('delivery') or {}).get('reply_target') or {}
        message_id = target.get('message_id')
        if quote_origin and not message_id:
            raise ValueError('The original Discord message ID is required to quote a recovered reply')
        channel_id = target.get('chat_id')
        if not channel_id:
            if target_type != 'group' or self.bot.get_guild(int(target_id)) is not None:
                raise ValueError('Discord recovery requires the original channel ID')
            channel_id = target_id
        channel = await self._get_channel(channel_id)
        content, files = await self.message_converter.yiri2target(message)
        first_kwargs = {}
        if quote_origin:
            first_kwargs['reference'] = discord.MessageReference(message_id=int(message_id), channel_id=int(channel.id))
            first_kwargs['mention_author'] = any(
                isinstance(component, platform_message.At) for component in message.root
            )
        sent = await send_split(channel.send, content, files=files, first_kwargs=first_kwargs)
        return self._message_result(sent)

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ):
        content, files = await self.message_converter.yiri2target(message)
        if isinstance(message_source.source_platform_object, discord.Interaction):
            followup = message_source.source_platform_object.followup
            chunks = split_discord_text(content or '') or [None]
            sent = []
            for index, chunk in enumerate(chunks):
                chunk_files = files if index == len(chunks) - 1 else []
                sent.append(await followup.send(content=chunk, files=chunk_files, wait=True))
            return self._message_result(sent)
        assert isinstance(message_source.source_platform_object, discord.Message)
        first_kwargs = {}
        if quote_origin:
            first_kwargs['reference'] = message_source.source_platform_object
            first_kwargs['mention_author'] = any(
                isinstance(component, platform_message.At) for component in message.root
            )
        sent = await send_split(
            message_source.source_platform_object.channel.send, content, files=files, first_kwargs=first_kwargs
        )
        return self._message_result(sent)

    async def _dispatch_gateway_tuple(self, kind: str, payload, bot_user_id: int | None):
        try:
            event = await self.event_converter.target2yiri((kind, payload), bot_user_id)
            if event:
                await self._dispatch_eba_event(event)
        except Exception:
            await self.logger.error(f'Error in discord {kind}: {traceback.format_exc()}')

    async def _dispatch_eba_event(self, event: platform_events.EBAEvent):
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

    async def call_platform_api(self, action: str, params: dict | None = None) -> dict:
        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

            raise NotSupportedError(f'call_platform_api:{action}')
        return await handler(self.bot, {} if params is None else params)

    def _prune_streams(self):
        now = time.time()
        for key, state in tuple(self._stream_buffer.items()):
            if now - state['updated_at'] > 1800:
                self._stream_buffer.pop(key, None)
        while len(self._stream_buffer) >= 100:
            self._stream_buffer.pop(next(iter(self._stream_buffer)), None)

    async def is_stream_output_supported(self) -> bool:
        return True

    async def create_message_card(self, message_id: str, event: platform_events.MessageEvent) -> bool:
        """Set up a stream context for progressive editing.

        The first non-empty reply_message_chunk will send the initial
        message; subsequent chunks edit it in place.
        """
        source = event.source_platform_object
        if not isinstance(source, discord.Message):
            return False
        self._prune_streams()
        self._stream_buffer[message_id] = {
            'channel': source.channel,
            'sent_message': None,  # discord.Message set on first send
            'last_content': '',
            'chunk_count': 0,
            'updated_at': time.time(),
        }
        return True

    async def reply_message_chunk(
        self,
        message_source: platform_events.MessageEvent,
        bot_message: typing.Any,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
        is_final: bool = False,
    ):
        msg_id = (
            bot_message.get('resp_message_id')
            if isinstance(bot_message, dict)
            else getattr(bot_message, 'resp_message_id', None)
        )

        tool_calls = (
            bot_message.get('tool_calls') if isinstance(bot_message, dict) else getattr(bot_message, 'tool_calls', None)
        )
        terminal = is_final and not tool_calls
        chunk_text = '\n\n'.join(m.text for m in message if isinstance(m, platform_message.Plain) and m.text)
        ctx = self._stream_buffer.get(msg_id) if msg_id else None
        if ctx is None:
            if terminal and message:
                await self.reply_message(message_source, message, quote_origin)
            return

        ctx['updated_at'] = time.time()
        ctx['chunk_count'] += 1
        if chunk_text:
            ctx['last_content'] = chunk_text

        try:
            content = ctx['last_content']
            sent = ctx['sent_message']
            if content:
                # Discord limits each message to 2000 characters. Keep the first
                # chunk as the live preview and deliver the remainder at completion.
                chunks = split_discord_text(content) or [content[:2000]]
                preview = chunks[0]
                if sent is None:
                    sent = await ctx['channel'].send(preview)
                    ctx['sent_message'] = sent
                elif is_final or ctx['chunk_count'] % self._STREAM_EDIT_INTERVAL == 0:
                    if preview != sent.content:
                        try:
                            ctx['sent_message'] = await sent.edit(content=preview)
                        except discord.NotFound:
                            ctx['sent_message'] = await ctx['channel'].send(preview)
                if terminal:
                    for chunk in chunks[1:]:
                        await ctx['channel'].send(chunk)
            if terminal:
                attachments = platform_message.MessageChain(
                    [
                        part
                        for part in message
                        if isinstance(part, (platform_message.Image, platform_message.File, platform_message.Voice))
                    ]
                )
                if attachments:
                    await self.reply_message(message_source, attachments, quote_origin)
        finally:
            # Tool-call completions are intermediate rounds, not the end of a reply.
            if terminal:
                self._stream_buffer.pop(msg_id, None)

    async def run_async(self):
        await self.bot.start(self.config['token'], reconnect=True)

    async def kill(self) -> bool:
        self._stream_buffer.clear()
        await self.bot.close()
        return True
