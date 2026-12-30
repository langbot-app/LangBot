"""Scheduled tasks that let a bot proactively act in one conversation.

When a ``conversation`` task is due, a ``schedule.triggered`` system event
enters the target conversation through the bot: the processor is the one the
bot's ``message.received`` route picks for that conversation (or a fixed Agent),
the bot's access control and outbound message policy apply, and what is sent
is written to the conversation's transcript and monitoring so the next turn
sees it. The instruction is event data, never a user message.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import inspect
import time
import typing

from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.provider import message as provider_message

from ..agent.schedule_event import ScheduledRunObserver, build_schedule_event, is_skip
from ..schedule.reminders import in_quiet_hours, parse_quiet_hours
from ..schedule.schemas import ConversationActionSpec, ReminderSpec
from ..schedule.spi import ErrorBucket, ScheduledExecutionContext, ScheduledExecutionResult
from .schedule_delivery import ScheduleDeliveryError, ScheduleDeliveryService

# Platform tools that send a message on the Agent's own initiative.
_SEND_TOOLS = frozenset({'platform_send_message', 'send_message', 'event_reply', 'reply_message'})


@dataclasses.dataclass
class _Target:
    """The processor that handles one scheduled event."""

    kind: str  # agent | event_processor | pipeline
    uuid: str
    route: dict[str, typing.Any] | None = None


class _Skip(Exception):
    def __init__(self, reason: str, bucket: ErrorBucket = ErrorBucket.SKIPPED, message: str | None = None):
        super().__init__(message or reason)
        self.reason = reason
        self.bucket = bucket


def _content_text(content: typing.Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(getattr(part, 'text', '') or '' for part in content if getattr(part, 'type', '') == 'text')
    return ''


def _final_text(items: list[typing.Any]) -> str:
    """The last complete assistant answer of a run.

    Streaming Runners such as Dify, Coze, n8n and Tbox never emit
    ``message.completed``; their answer is the final ``message.delta`` snapshot.
    """
    final_chunk = None
    for item in reversed(items):
        if isinstance(item, provider_message.MessageChunk):
            if final_chunk is None and item.is_final and item.role == 'assistant' and not item.tool_calls:
                final_chunk = item
            continue
        if isinstance(item, provider_message.Message) and item.role == 'assistant' and not item.tool_calls:
            return _content_text(item.content)
    if final_chunk is not None:
        if final_chunk.all_content is not None:
            return final_chunk.all_content
        return _content_text(final_chunk.content)
    return ''


def _visible(text: str) -> str:
    import re

    return re.sub(r'<think>.*?(?:</think>|$)', '', text or '', flags=re.IGNORECASE | re.DOTALL).strip()


class ConversationScheduledExecutor:
    def __init__(self, ap: typing.Any = None, *, delivery_service: ScheduleDeliveryService | None = None):
        self.ap = ap
        self.delivery = delivery_service or ScheduleDeliveryService(ap)

    # ------------------------------------------------------------------ entry

    async def execute(self, context: ScheduledExecutionContext) -> ScheduledExecutionResult:
        try:
            spec = ConversationActionSpec.model_validate(context.action_spec)
        except (ValueError, TypeError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='invalid_action_spec', error_message=str(exc)
            )
        return await self.run(
            context,
            bot_uuid=spec.bot_uuid,
            target_type=spec.target.target_type,
            target_id=spec.target.target_id,
            agent_uuid=getattr(spec.processor, 'agent_uuid', None),
            pipeline_uuid=getattr(spec.processor, 'pipeline_uuid', None),
            instruction=spec.instruction,
            instruction_author=spec.instruction_author,
            allow_skip=spec.allow_skip,
            reminder=spec.reminder,
        )

    async def run(
        self,
        context: ScheduledExecutionContext,
        *,
        bot_uuid: str,
        target_type: str,
        target_id: str,
        agent_uuid: str | None,
        instruction: str,
        instruction_author: str = 'member',
        allow_skip: bool = True,
        pipeline_uuid: str | None = None,
        reminder: ReminderSpec | None = None,
    ) -> ScheduledExecutionResult:
        """Run one occurrence; ``agent_uuid`` None means "the processor the route picks"."""
        try:
            execution_context = await self.delivery._execution_context(context.workspace_uuid, bot_uuid)
            if not hasattr(execution_context, 'workspace_uuid'):
                raise _Skip('execution_binding_unavailable', ErrorBucket.TEMPORARY_UNAVAILABLE)
            runtime_bot = await self._runtime_bot(context.workspace_uuid, execution_context, bot_uuid)
            if reminder is not None:
                await self._check_reminder(context, reminder)
            target = await self._target(
                execution_context,
                runtime_bot,
                target_type,
                target_id,
                agent_uuid=agent_uuid,
                pipeline_uuid=pipeline_uuid,
                fallback=reminder is not None,
            )
            policy = await self.ap.message_policy_mgr.get_runtime(
                execution_context,
                bot_uuid,
                route_id=str((target.route or {}).get('id') or '') or None,
                pipeline_uuid=target.uuid if target.kind == 'pipeline' else None,
            )
            if not policy.check_access(target_type, target_id, None).allowed:
                raise _Skip('session_banned')
            event = build_schedule_event(
                workspace_uuid=context.workspace_uuid,
                task_uuid=context.task_uuid,
                run_uuid=context.run_uuid,
                task_name=context.task_name,
                trigger_source=context.trigger_source,
                scheduled_for=context.scheduled_for,
                timezone_name=context.timezone,
                instruction=instruction,
                instruction_author=instruction_author,
                allow_skip=allow_skip,
                bot_uuid=bot_uuid,
                target_type=target_type,
                target_id=target_id,
                origin_schedule_task_uuid=context.origin_schedule_task_uuid,
                trigger_depth=max(context.trigger_depth, reminder.chain_depth if reminder else 0),
                extra=self._reminder_data(reminder),
            )
            adapter = getattr(runtime_bot, 'adapter', None)
            if adapter is not None:
                from .botmgr import RuntimeBot

                event.delivery.platform_capabilities = {
                    'adapter': adapter.__class__.__name__,
                    'event_type': event.event_type,
                    'supported_apis': RuntimeBot._get_adapter_supported_apis(adapter),
                }
            text, run, sent, processor = await self._invoke(execution_context, event, target, adapter)
        except _Skip as skip:
            return ScheduledExecutionResult.failure(skip.bucket, reason=skip.reason, error_message=str(skip))
        except ScheduleDeliveryError as exc:
            return ScheduledExecutionResult.failure(exc.bucket, reason=str(exc))
        except Exception as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='agent_execution_failed', error_message=str(exc)
            )

        run_id = run.run_id
        if run.cancelled:
            return ScheduledExecutionResult(status='cancelled', status_reason='runner_cancelled', agent_run_id=run_id)
        text = _visible(text)
        if is_skip(text) or (sent and text in sent):
            # Nothing (more) to say: the Agent chose silence or already sent it itself.
            return ScheduledExecutionResult.success(
                None, status_reason='agent_skipped' if not sent else 'agent_sent', agent_run_id=run_id
            )
        try:
            message_id = await self.delivery.deliver(
                context.workspace_uuid,
                bot_uuid,
                target_type,
                target_id,
                [{'type': 'Plain', 'text': text}],
                run_id=context.run_uuid,
                processor=processor,
                agent_run_id=run_id,
                route_id=str((target.route or {}).get('id') or '') or None,
            )
        except ScheduleDeliveryError as exc:
            return ScheduledExecutionResult.failure(
                exc.bucket, reason=str(exc), result_summary=text, agent_run_id=run_id
            )
        return ScheduledExecutionResult.success(text, agent_run_id=run_id, monitoring_message_id=message_id)

    # -------------------------------------------------------------- reminders

    async def _check_reminder(self, context: ScheduledExecutionContext, reminder: ReminderSpec) -> None:
        if reminder.expires_at and dt.datetime.fromisoformat(reminder.expires_at) <= dt.datetime.now(dt.timezone.utc):
            repository = getattr(getattr(self.ap, 'scheduler_mgr', None), 'repository', None)
            if repository is not None:
                await repository.archive_task(context.workspace_uuid, context.task_uuid, reason='reminder_expired')
            raise _Skip('reminder_expired')
        # A manual run is someone explicitly asking for it now.
        if reminder.quiet_hours and context.trigger_source != 'manual':
            from ..i18n.workspace import get_workspace_quiet_hours, get_workspace_timezone

            zone = await get_workspace_timezone(self.ap, context.workspace_uuid)
            hours = parse_quiet_hours(await get_workspace_quiet_hours(self.ap, context.workspace_uuid))
            if in_quiet_hours(hours, zone):
                raise _Skip('quiet_hours')

    @staticmethod
    def _reminder_data(reminder: ReminderSpec | None) -> dict[str, typing.Any] | None:
        if reminder is None:
            return None
        origin = {'creator_id': reminder.creator_id, 'user_request_excerpt': reminder.user_request_excerpt}
        return {'reminder': {key: value for key, value in origin.items() if value}}

    # --------------------------------------------------------------- routing

    async def _target(
        self, execution_context, runtime_bot, target_type, target_id, *, agent_uuid, pipeline_uuid, fallback
    ) -> _Target:
        """The fixed processor; a reminder whose processor is gone follows the route instead."""
        if agent_uuid:
            agent = await self.ap.agent_service.get_agent(execution_context, agent_uuid) if fallback else True
            # get_agent also resolves Chats; a fixed Agent must still be one.
            if agent is True or (agent and agent.get('kind') in {'agent', 'event_processor'}):
                return _Target('agent', agent_uuid)
        elif pipeline_uuid:
            if not fallback or await self.ap.pipeline_service.get_pipeline(execution_context, pipeline_uuid):
                return _Target('pipeline', pipeline_uuid)
        return self._route(runtime_bot, target_type, target_id)

    async def _runtime_bot(self, workspace_uuid: str, execution_context: typing.Any, bot_uuid: str) -> typing.Any:
        bot = await self.delivery._bot(workspace_uuid, bot_uuid, execution_context)
        if bot is None:
            raise _Skip('bot_not_found', ErrorBucket.PERMANENT_INVALID)
        if getattr(bot, 'enable', None) is False or (isinstance(bot, dict) and bot.get('enable') is False):
            raise _Skip('bot_disabled')
        runtime_bot = self.delivery._runtime_bot(execution_context, bot_uuid)
        if runtime_bot is None:
            raise _Skip('bot_not_running', ErrorBucket.TEMPORARY_UNAVAILABLE)
        return runtime_bot

    @staticmethod
    def _probe_event(runtime_bot: typing.Any, target_type: str, target_id: str) -> platform_events.MessageReceivedEvent:
        """A message-shaped probe used only to evaluate the bot's routes for a conversation."""
        group = target_type == 'group'
        return platform_events.MessageReceivedEvent(
            message_chain=platform_message.MessageChain([]),
            sender=platform_entities.User(id=''),
            chat_type=platform_entities.ChatType.GROUP if group else platform_entities.ChatType.PRIVATE,
            chat_id=target_id,
            group=platform_entities.UserGroup(id=target_id, name='') if group else None,
            timestamp=time.time(),
            bot_uuid=getattr(getattr(runtime_bot, 'bot_entity', None), 'uuid', None),
        )

    def _route(self, runtime_bot: typing.Any, target_type: str, target_id: str) -> _Target:
        selected, _ = runtime_bot.diagnose_eba_event_binding(
            self._probe_event(runtime_bot, target_type, target_id), 'message.received'
        )
        kind = (selected or {}).get('target_type')
        if not selected or kind == 'discard':
            raise _Skip('no_route')
        if kind not in {'agent', 'event_processor', 'pipeline'}:
            # Workflows have their own schedule start; commands answer commands.
            raise _Skip('route_processor_unsupported')
        return _Target(kind, str(selected.get('target_uuid') or ''), selected)

    # ------------------------------------------------------------- execution

    async def _invoke(self, execution_context, event, target: _Target, adapter):
        """Run the processor; return (final text, run observer, texts it sent itself, monitoring processor)."""
        orchestrator = self.ap.agent_run_orchestrator
        sent: list[str] = []
        run = ScheduledRunObserver()
        pending: dict[str, str] = {}

        async def observe(result: dict) -> None:
            data = result.get('data') if isinstance(result.get('data'), dict) else {}
            await run.observe(result)
            if result.get('type') == 'tool.call.started' and data.get('tool_name') in _SEND_TOOLS:
                params = data.get('parameters') if isinstance(data.get('parameters'), dict) else {}
                destination = event.delivery.reply_target or {}
                target_type = params.get('target_type', destination.get('target_type'))
                target_id = params.get('target_id', destination.get('target_id'))
                # The trace keeps the original arguments, but execute_platform_tool trims the recipient ID.
                if data.get('tool_name') == 'platform_send_message' and isinstance(target_id, str):
                    target_id = target_id.strip()
                if target_type != destination.get('target_type') or target_id != destination.get('target_id'):
                    return
                pending[str(data.get('tool_call_id') or '')] = str(params.get('text') or '')
            elif result.get('type') == 'tool.call.completed' and not data.get('error'):
                text = pending.pop(str(data.get('tool_call_id') or ''), None)
                if text is not None:
                    sent.append(text.strip())

        adapter_context: dict[str, typing.Any] = {
            '_delivery_adapter': adapter,
            '_result_observer': observe,
            '_host_writes_transcript': True,
        }
        bound_plugins = None
        if target.kind == 'pipeline':
            pipeline = await self.ap.pipeline_service.get_pipeline(execution_context, target.uuid, include_secret=True)
            if not pipeline:
                raise _Skip('processor_not_found', ErrorBucket.PERMANENT_INVALID)
            from ..agent.runner.pipeline_entry import build_pipeline_query

            pipeline_context = dataclasses.replace(execution_context, pipeline_uuid=target.uuid)
            query, binding, bound_plugins = await build_pipeline_query(
                self.ap, pipeline_context, event, target.uuid, pipeline
            )
            adapter_context.update(
                {'_query': query, '_execution_context': pipeline_context, 'query_id': query.query_id}
            )
            processor = {'id': target.uuid, 'name': pipeline.get('name') or target.uuid}
        else:
            agent = await self.ap.agent_service.get_agent(execution_context, target.uuid)
            if not agent or (target.route is not None and agent.get('kind') != target.kind):
                raise _Skip('processor_not_found', ErrorBucket.PERMANENT_INVALID)
            if agent.get('kind') not in {'agent', 'event_processor'}:
                raise _Skip('route_processor_unsupported')
            from .botmgr import RuntimeBot

            binding = RuntimeBot._agent_product_to_binding(
                agent, target.route or {}, event.event_type, str(event.bot_id or '')
            )
            if binding is None:
                raise _Skip('processor_not_found', ErrorBucket.PERMANENT_INVALID)
            adapter_context['_execution_context'] = execution_context
            processor = {'id': target.uuid, 'name': agent.get('name') or target.uuid}

        stream = orchestrator.run(event, binding, bound_plugins=bound_plugins, adapter_context=adapter_context)
        if inspect.isawaitable(stream):
            stream = await stream
        items = await run.collect(stream)
        return _final_text(items), run, sent, processor


__all__ = ['ConversationScheduledExecutor']
