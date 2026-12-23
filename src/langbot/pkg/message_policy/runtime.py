"""Compiled message policy: the checks and reply handling one route applies.

A runtime is built once per effective policy and holds the state that depends
on it (group rule matchers, the content filter chain, the long-text strategy).
Messaging stages call it in place; other processors call the same methods
around their own work.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import base64
import random
import typing

import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
import langbot_plugin.api.entities.builtin.platform.events as platform_events
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.provider.message as provider_message

from . import schema

if typing.TYPE_CHECKING:
    from ..core import app


@dataclasses.dataclass
class AccessVerdict:
    """Outcome of an admission check."""

    allowed: bool
    console_notice: str = ''


@dataclasses.dataclass
class FilterVerdict:
    """Outcome of a content filter pass."""

    allowed: bool
    text: str = ''
    """The text to continue with; only meaningful when ``rewritten`` is set."""
    rewritten: bool = False
    user_notice: str = ''
    console_notice: str = ''
    policy_item: str = 'safety.content-filter'


class MessagePolicyRuntime:
    """One effective message policy, ready to be applied to messages."""

    def __init__(
        self,
        ap: app.Application,
        policy: dict[str, typing.Any],
        *,
        bot_uuid: str = '',
        route_id: str | None = None,
        rate_limiter: typing.Any = None,
    ):
        self.ap = ap
        # The runtime owns its copy: compiling may adjust it (font fallback).
        self.policy = schema.coerce_policy(schema.resolve_policy(policy))
        self.bot_uuid = bot_uuid
        self.route_id = route_id
        self.rate_limiter = rate_limiter
        self.rule_matchers: list[typing.Any] = []
        self.filter_chain: list[typing.Any] = []
        self.long_text_strategy: typing.Any = None

    async def initialize(self) -> None:
        # Loading the stage registry first keeps the import order the
        # application uses; the leaf modules below depend on it.
        from ..pipeline import pipelinemgr  # noqa: F401
        from ..pipeline.cntfilter import filter as filter_model
        from ..pipeline.cntfilter import filters as filter_impls
        from ..pipeline.longtext import strategies as strategy_impls
        from ..pipeline.ratelimit import algos as algo_impls
        from ..pipeline.resprule import rule as rule_model
        from ..pipeline.resprule import rules as rule_impls
        from ..utils import importutil

        for package in (rule_impls, filter_impls, strategy_impls, algo_impls):
            importutil.import_modules_in_pkg(package)

        self.rule_matchers = []
        for rule_cls in rule_model.preregisetered_rules:
            matcher = rule_cls(self.ap)
            await matcher.initialize()
            self.rule_matchers.append(matcher)

        required = ['content-ignore']
        if self.policy['safety']['content-filter']['check-sensitive-words']:
            required.append('ban-word-filter')
        by_name = {cls.name: cls for cls in filter_model.preregistered_filters}
        missing = [name for name in required if name not in by_name]
        if missing:
            raise ValueError(f'Content filter not found: {", ".join(missing)}')
        self.filter_chain = [by_name[name](self.ap) for name in required]
        for content_filter in self.filter_chain:
            await content_filter.initialize()

        await self._initialize_long_text()

        if self.rate_limiter is None:
            self.rate_limiter = await create_rate_limiter(self.ap)

    async def _initialize_long_text(self) -> None:
        from ..pipeline.longtext import strategy as strategy_model

        config = self.policy['output']['message-conversion']
        if config['strategy'] == 'none':
            self.long_text_strategy = None
            return

        if config['strategy'] in ('image', 'html'):
            return

        for strategy_cls in strategy_model.preregistered_strategies:
            if strategy_cls.name == config['strategy']:
                self.long_text_strategy = strategy_cls(self.ap)
                break
        else:
            raise ValueError(f'Long message processing strategy not found: {config["strategy"]}')

        await self.long_text_strategy.initialize()

    # ------------------------------------------------------------------ config

    def overlay(self, config: typing.Any) -> dict[str, typing.Any]:
        """Return ``config`` with this policy laid over it under the legacy key names."""
        return schema.overlay_policy(config, self.policy)

    def attach(self, query: pipeline_query.Query, config: typing.Any = None) -> None:
        """Bind this policy to a query and expose it through ``query.pipeline_config``."""
        object.__setattr__(query, '_message_policy', self)
        object.__setattr__(query, '_listener_plugins', schema.enabled_plugins(self.policy))
        if getattr(query, '_raw_pipeline_config', None) is None:
            raw_config = config if isinstance(config, dict) else query.pipeline_config
            if isinstance(raw_config, dict):
                object.__setattr__(query, '_raw_pipeline_config', copy.deepcopy(raw_config))
        query.pipeline_config = self.overlay(query.pipeline_config if config is None else config)

    @property
    def quote_origin(self) -> bool:
        return self.policy['output']['misc']['quote-origin']

    @property
    def at_sender(self) -> bool:
        return self.policy['output']['misc']['at-sender']

    # ---------------------------------------------------------------- admission

    @staticmethod
    def _is_topic_thread_suffix(thread_id: str) -> bool:
        """Return whether ``thread_id`` is a positive ASCII integer."""
        return bool(thread_id) and thread_id.isascii() and thread_id.isdigit() and int(thread_id) > 0

    @staticmethod
    def _session_ids(launcher_id: typing.Any) -> tuple[str, str | None]:
        """Return ``(full_id, base_chat_id)`` for a launcher id.

        Forum topics, private-chat topics and linked channel comment threads use
        ``{chat_id}#{thread_id}``. The suffix stays on the launcher id so replies
        and per-topic context keep working. ``base_chat_id`` is set only when the
        base is non-empty and the suffix is a positive ASCII integer, matching
        Telegram's ``topic_thread_id`` contract. Custom session ids that merely
        contain ``#`` are left unchanged. Ordinary supergroup replies are not
        stored this way.
        """
        full_id = str(launcher_id)
        base_id, separator, thread_id = full_id.partition('#')
        if not separator or not base_id or not MessagePolicyRuntime._is_topic_thread_suffix(thread_id):
            return full_id, None
        return full_id, base_id

    def check_access(
        self,
        launcher_type: str,
        launcher_id: typing.Any,
        sender_id: typing.Any,
    ) -> AccessVerdict:
        """Apply the session blacklist or whitelist.

        ``group_<id>``, ``person_<id>`` and ``*_<id>`` match that chat and every
        ``<id>#<thread>`` topic or comment thread whose suffix is a positive
        integer. ``<type>_<id>#<thread>`` matches only that thread. A policy has
        one mode, so both entries are the same kind of rule: any hit allows
        (whitelist) or blocks (blacklist). The topic entry does not exempt a
        chat that is already listed, and listing a topic does not narrow the
        chat entry.

        ``group_*`` and ``person_*`` match every chat of that type.
        ``*_<id>`` matches that sender in any chat, and a chat whose id or
        topic base id is ``<id>``. It does not match a thread id on its own.
        """
        access = self.policy['trigger']['access-control']
        mode = access['mode']
        sess_list = access[mode]
        full_id, base_id = self._session_ids(launcher_id)
        session_keys = {f'{launcher_type}_{full_id}'}
        # ``*_<id>`` matches the sender, the full launcher id, and the chat id
        # under a ``#<thread>`` topic suffix.
        identity_keys = {full_id, str(sender_id)}
        if base_id is not None:
            session_keys.add(f'{launcher_type}_{base_id}')
            identity_keys.add(base_id)

        found = False
        if (launcher_type == 'group' and 'group_*' in sess_list) or (
            launcher_type == 'person' and 'person_*' in sess_list
        ):
            found = True
        else:
            for sess in sess_list:
                if sess in session_keys:
                    found = True
                    break
                if sess.startswith('*_') and sess[2:] in identity_keys:
                    found = True
                    break

        allowed = found if mode == 'whitelist' else not found
        return AccessVerdict(
            allowed=allowed,
            console_notice=''
            if allowed
            else f'Ignore message according to access control: {launcher_type}_{launcher_id}',
        )

    async def match_group_rules(self, query: pipeline_query.Query) -> bool:
        """Return whether a group message satisfies the group respond rules.

        A matching rule may rewrite the message (the bot mention and a matched
        prefix are removed); the rewrite is applied to ``query.message_chain``.
        """
        rules = self.policy['trigger']['group-respond-rules']
        if rules.get('enabled', True) is False:
            return True
        for matcher in self.rule_matchers:
            res = await matcher.match(str(query.message_chain), query.message_chain, rules, query)
            if res.matching:
                query.message_chain = res.replacement
                return True
        return False

    # --------------------------------------------------------------- rate limit

    @contextlib.asynccontextmanager
    async def admit(self, query, text=None, *, preview=False, skip_group_rules=False):
        """Yield the policy item that drops ``query``, or None when it is admitted.

        ``skip_group_rules`` admits a group message without the group respond
        rules (a registered command on a bot that allows it). Every other check
        still applies; ``query._group_rules_bypassed`` records that the rules
        were skipped.
        """
        from ..i18n import pipeline_notice

        object.__setattr__(query, '_policy_drop_notice', None)
        launcher = query.launcher_type.value
        bypassed = launcher == 'group' and skip_group_rules
        object.__setattr__(query, '_group_rules_bypassed', bypassed)
        if not self.check_access(launcher, query.launcher_id, query.sender_id).allowed:
            yield 'trigger.access-control'
        elif launcher == 'group' and not bypassed and not await self.match_group_rules(query):
            yield 'trigger.group-respond-rules'
        elif (
            self.policy['safety']['rate-limit'].get('enabled', True) and self.rate_limiter.would_drop(query)
            if preview
            else not await self.acquire_rate_limit(query)
        ):
            if not preview:
                object.__setattr__(
                    query,
                    '_policy_drop_notice',
                    pipeline_notice(query, 'rate-limit-hint', 'Too many requests. Please try again later.'),
                )
            yield 'safety.rate-limit'
        else:
            try:
                verdict = await self.filter_inbound(query, str(query.message_chain) if text is None else text)
                if not verdict.allowed and not preview and verdict.user_notice:
                    object.__setattr__(query, '_policy_drop_notice', verdict.user_notice)
                yield None if verdict.allowed else verdict.policy_item
            finally:
                if not preview:
                    await self.release_rate_limit(query)

    async def acquire_rate_limit(self, query: pipeline_query.Query) -> bool:
        """Take one slot in the session's window; False means the message is dropped."""
        if self.policy['safety']['rate-limit'].get('enabled', True) is False:
            return True
        return await self.rate_limiter.require_access(query, query.launcher_type.value, query.launcher_id)

    async def release_rate_limit(self, query: pipeline_query.Query) -> None:
        if self.policy['safety']['rate-limit'].get('enabled', True) is False:
            return
        await self.rate_limiter.release_access(query, query.launcher_type.value, query.launcher_id)

    # ----------------------------------------------------------- content filter

    async def filter_inbound(self, query: pipeline_query.Query, message: str) -> FilterVerdict:
        """Check an incoming text. Only a PASS from every filter lets it through."""
        from ..pipeline.cntfilter import entities as filter_entities

        if self.policy['safety']['content-filter']['scope'] == 'output-msg':
            return FilterVerdict(allowed=True)
        if not message.strip():
            return FilterVerdict(allowed=True)
        original = message
        for content_filter in self.filter_chain:
            if filter_entities.EnableStage.PRE not in content_filter.enable_stages:
                continue
            result = await content_filter.process(query, message)
            if result.level in (filter_entities.ResultLevel.BLOCK, filter_entities.ResultLevel.MASKED):
                return FilterVerdict(
                    allowed=False,
                    user_notice=result.user_notice,
                    console_notice=result.console_notice,
                    policy_item='trigger.ignore-rules'
                    if content_filter.name == 'content-ignore'
                    else 'safety.content-filter',
                )
            if result.level == filter_entities.ResultLevel.PASS:
                message = result.replacement
        return FilterVerdict(allowed=True, text=message, rewritten=message != original)

    async def filter_outbound(self, query: pipeline_query.Query, message: str) -> FilterVerdict:
        """Check an outgoing text. Masked text passes; only a BLOCK stops it."""
        from ..pipeline.cntfilter import entities as filter_entities

        if self.policy['safety']['content-filter']['scope'] == 'income-msg':
            return FilterVerdict(allowed=True)
        original = message
        message = message.strip()
        for content_filter in self.filter_chain:
            if filter_entities.EnableStage.POST not in content_filter.enable_stages:
                continue
            result = await content_filter.process(query, message)
            if result.level == filter_entities.ResultLevel.BLOCK:
                await self.record_output(query, [{'kind': 'outbound_block'}])
                return FilterVerdict(
                    allowed=False,
                    user_notice=result.user_notice,
                    console_notice=result.console_notice,
                )
            if result.level in (filter_entities.ResultLevel.PASS, filter_entities.ResultLevel.MASKED):
                message = result.replacement
        return FilterVerdict(allowed=True, text=message, rewritten=message != original)

    # ---------------------------------------------------------------- long text

    async def process_long_text(
        self,
        query: pipeline_query.Query,
        message_chain: platform_message.MessageChain,
    ) -> platform_message.MessageChain:
        """Return the chain to send: converted when it is plain text over the threshold."""
        config = self.policy['output']['message-conversion']
        if config['strategy'] == 'none':
            self.ap.logger.debug('Long message processing strategy is not set, skip long message processing.')
            return message_chain

        if any(not isinstance(component, platform_message.Plain) for component in message_chain):
            self.ap.logger.debug('Message contains non-Plain components, skip long message processing.')
            return message_chain

        if len(str(message_chain)) > config['threshold']:
            text = str(message_chain)
            if config['strategy'] in ('image', 'html'):
                from ..render import service

                payload = service.Card(template=config['template'] if config['strategy'] == 'html' else '')
                pages, reason = await service.message_pages(
                    self.ap,
                    query._execution_context,
                    text,
                    payload,
                    font_path=config['font-path'],
                    bot_name=getattr(query, 'bot_name', ''),
                    sender_name=getattr(query, 'sender_name', ''),
                )
                if reason:
                    await self.record_output(query, [{'kind': 'too_large', 'reason': reason}])
                if not pages:
                    return message_chain
                converted = platform_message.MessageChain(
                    [platform_message.Image(base64=base64.b64encode(page[0]).decode()) for page in pages]
                )
            else:
                converted = platform_message.MessageChain(await self.long_text_strategy.process(text, query))
            object.__setattr__(query, '_policy_long_text', config['strategy'])
            return converted
        return message_chain

    # ------------------------------------------------------------------ sending

    async def wait_force_delay(self) -> float:
        """Sleep for the configured forced reply delay."""
        delay = self.policy['output']['force-delay']
        random_delay = random.uniform(delay['min'], delay['max'])
        self.ap.logger.debug('根据规则强制延迟回复: %s s', random_delay)
        await asyncio.sleep(random_delay)
        return random_delay

    def mention_sender(
        self,
        message_event: typing.Any,
        message_chain: platform_message.MessageChain,
    ) -> None:
        """Prepend an @sender to a group reply when the policy asks for it."""
        if self.at_sender and isinstance(message_event, platform_events.GroupMessage):
            message_chain.insert(0, platform_message.At(target=message_event.sender.id))

    async def record_output(self, query, actions):
        from ..telemetry.message_policy import observe

        context = getattr(query, '_execution_context', None)
        if not context:
            return
        for action in actions:
            observe(self.ap, context, 'output.transform', kind=action['kind'])
            if action['kind'] == 'outbound_block':
                route = getattr(query, '_policy_route', None)
                reason = schema.drop_reason(self.bot_uuid, route, 'safety.content-filter')
                observe(self.ap, context, 'policy.drop', item='outbound-content-filter', layer=reason.split(':', 1)[0])
        service = getattr(self.ap, 'monitoring_service', None)
        ingress = getattr(query, '_policy_ingress_id', None)
        if service and ingress and actions:
            try:
                await service.record_policy_event(context, ingress, {'type': 'output', 'actions': actions})
            except Exception as exc:
                self.ap.logger.warning('Failed to record output policy: %s', type(exc).__name__)

    async def finish_output(self, query, delay, mentioned):
        actions = []
        if strategy := getattr(query, '_policy_long_text', None):
            actions.append({'kind': 'long_text', 'strategy': strategy})
            object.__setattr__(query, '_policy_long_text', None)
        if delay:
            actions.append({'kind': 'delay', 'ms': round(delay * 1000)})
        if mentioned:
            actions.append({'kind': 'at'})
        if self.quote_origin:
            actions.append({'kind': 'quote'})
        await self.record_output(query, actions)

    async def prepare_reply_chain(self, query, chain):
        verdict = await self.filter_outbound(query, str(chain))
        if not verdict.allowed:
            return
        if verdict.rewritten and verdict.text != str(chain).strip():
            chain = platform_message.MessageChain([platform_message.Plain(text=verdict.text)])
        chain = await self.process_long_text(query, chain)
        delay = await self.wait_force_delay()
        length = len(chain)
        self.mention_sender(query.message_event, chain)
        await self.finish_output(query, delay, len(chain) != length)
        return chain

    async def send_command_reply(self, query, chain, quote_origin=False, *, handled_by=None, run_id=None):
        """Send a command's reply and keep it in monitoring.

        ``handled_by`` names who answered (``command:<name>``, or the plugin that
        intercepted the command); ``run_id`` links a command processor run.
        """
        from ..pipeline.monitoring_helper import MonitoringHelper

        chain = await self.prepare_reply_chain(query, chain)
        if chain is None:
            return
        handled_by = handled_by or 'command'
        try:
            await query.adapter.reply_message(
                message_source=query.message_event, message=chain, quote_origin=quote_origin or self.quote_origin
            )
        except Exception as exc:
            await MonitoringHelper.record_command_reply(
                self.ap, query, chain, handled_by=handled_by, run_id=run_id, error=exc
            )
            raise
        await MonitoringHelper.record_command_reply(self.ap, query, chain, handled_by=handled_by, run_id=run_id)

    async def send_reply(self, query: pipeline_query.Query) -> None:
        """Send the latest reply chain of a query back to its conversation."""
        from ..pipeline import plugin_diagnostics

        delay = await self.wait_force_delay()
        length = len(query.resp_message_chain[-1])
        self.mention_sender(query.message_event, query.resp_message_chain[-1])
        await self.finish_output(query, delay, len(query.resp_message_chain[-1]) != length)

        quote_origin = self.quote_origin

        has_chunks = any(isinstance(msg, provider_message.MessageChunk) for msg in query.resp_messages)
        response_index = len(query.resp_message_chain) - 1
        message_chain = query.resp_message_chain[-1]

        is_streaming_response = False
        is_final = False
        try:
            is_streaming_response = await query.adapter.is_stream_output_supported() and has_chunks
            if is_streaming_response:
                is_final = query.resp_messages[-1].is_final
                await query.adapter.reply_message_chunk(
                    message_source=query.message_event,
                    bot_message=query.resp_messages[-1],
                    message=message_chain,
                    quote_origin=quote_origin,
                    is_final=is_final,
                )
            else:
                await query.adapter.reply_message(
                    message_source=query.message_event,
                    message=message_chain,
                    quote_origin=quote_origin,
                )
        except Exception as e:
            await plugin_diagnostics.notify_response_delivery_failure(
                self.ap,
                query,
                response_index,
                message_chain,
                e,
            )
            plugin_diagnostics.clear_response_source(query, response_index)
            if is_streaming_response:
                self.ap.logger.warning(
                    'Streaming response delivery failed; continuing runner event consumption: %s',
                    e,
                )
                if is_final:
                    try:
                        await query.adapter.reply_message(
                            message_source=query.message_event,
                            message=message_chain,
                            quote_origin=quote_origin,
                        )
                    except Exception as fallback_error:
                        self.ap.logger.warning(
                            'Final non-streaming response fallback also failed: %s',
                            fallback_error,
                        )
                return
            raise
        plugin_diagnostics.clear_response_source(query, response_index)

    def build_notice(
        self,
        message_event: typing.Any,
        notice: typing.Any,
    ) -> platform_message.MessageChain:
        """Turn a user notice into the chain to send, with @sender applied."""
        if isinstance(notice, str):
            notice = platform_message.MessageChain([platform_message.Plain(text=notice)])
        elif isinstance(notice, list):
            notice = platform_message.MessageChain(*notice)
        self.mention_sender(message_event, notice)
        return notice

    async def send_notice(
        self,
        query: pipeline_query.Query,
        notice: platform_message.MessageChain,
        *,
        before_send: typing.Callable[[], typing.Awaitable[typing.Any]] | None = None,
        reply_options: dict[str, typing.Any] | None = None,
        progress: bool = False,
        is_final: bool | None = None,
    ) -> None:
        """Send a prepared user notice (hint, error) to the conversation."""
        stream_output_supported = await query.adapter.is_stream_output_supported()
        if before_send is not None:
            await before_send()
        if progress:
            progress_reply = getattr(query.adapter, 'reply_progress', None)
            if progress_reply is not None:
                await progress_reply(query.message_event, notice, quote_origin=self.quote_origin)
            else:
                await query.adapter.reply_message(
                    message_source=query.message_event, message=notice, quote_origin=self.quote_origin
                )
        elif (
            stream_output_supported
            and query.resp_messages
            # A plugin reply is stored as a bare MessageChain: it has no stream
            # state (tool_calls, resp_message_id) for the adapter to continue.
            and not isinstance(query.resp_messages[-1], platform_message.MessageChain)
        ):
            await query.adapter.reply_message_chunk(
                message_source=query.message_event,
                bot_message=query.resp_messages[-1],
                message=notice,
                quote_origin=self.quote_origin,
                is_final=getattr(query.resp_messages[-1], 'is_final', True) if is_final is None else is_final,
            )
        else:
            await query.adapter.reply_message(
                message_source=query.message_event,
                message=notice,
                quote_origin=self.quote_origin,
                **(reply_options or {}),
            )


async def create_rate_limiter(ap: app.Application) -> typing.Any:
    """Create the session rate limiter shared by every policy of an application."""
    from ..pipeline import pipelinemgr  # noqa: F401
    from ..pipeline.ratelimit import algo as algo_model
    from ..pipeline.ratelimit import algos as algo_impls
    from ..utils import importutil

    importutil.import_modules_in_pkg(algo_impls)
    algo_name = 'fixwin'
    for algo_cls in algo_model.preregistered_algos:
        if algo_cls.name == algo_name:
            limiter = algo_cls(ap)
            await limiter.initialize()
            return limiter
    raise ValueError(f'未知的限速算法: {algo_name}')
