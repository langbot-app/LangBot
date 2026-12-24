"""Platform delivery used by scheduled-task executors.

The service accepts only tenant-scoped identifiers and keeps platform-specific
lookups behind the existing BotService/PlatformManager seams.
"""

from __future__ import annotations

import inspect
import logging
import socket
import uuid
from typing import Any

import aiohttp
import httpx
import requests

from ..schedule.spi import ErrorBucket


logger = logging.getLogger(__name__)


def chain_text(message_chain: Any) -> str:
    """Plain text of a normalized message chain (component dicts)."""
    parts = []
    for component in message_chain or []:
        if isinstance(component, dict) and component.get('type') == 'Plain':
            parts.append(str(component.get('text') or ''))
    return ''.join(parts).strip()


def policy_query(execution_context: Any, event: Any, runtime: Any, *, adapter: Any = None, config: Any = None) -> Any:
    """A minimal Query the message policy can evaluate an outbound proactive message on.

    It has no sender: nobody is mentioned and nothing is quoted.
    """
    from ..agent.runner.execution_context import build_execution_query

    query = build_execution_query(event, [], execution_context)
    query.adapter = adapter
    runtime.attach(query, config or {})
    object.__setattr__(query, '_execution_context', execution_context)
    return query


def _send_error_bucket(exc: Exception) -> ErrorBucket:
    """Only retry a non-idempotent send when the failure indicates non-delivery."""
    if isinstance(
        exc,
        (
            ConnectionRefusedError,
            socket.gaierror,
            aiohttp.ClientConnectorError,
            aiohttp.ConnectionTimeoutError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            requests.exceptions.ConnectTimeout,
        ),
    ):
        return ErrorBucket.TEMPORARY_UNAVAILABLE

    # A read timeout can carry a status from an intermediary. In particular,
    # requests timeouts also inherit OSError. Neither proves the send failed.
    if isinstance(exc, (TimeoutError, httpx.TimeoutException, requests.exceptions.Timeout)):
        return ErrorBucket.DELIVERY_UNKNOWN

    response = getattr(exc, 'response', None)
    status = getattr(exc, 'status_code', None) or getattr(exc, 'status', None) or getattr(response, 'status_code', None)
    if status == 503:
        return ErrorBucket.TEMPORARY_UNAVAILABLE
    # A reset, broken pipe or gateway error can follow an accepted send.
    return ErrorBucket.DELIVERY_UNKNOWN


class ScheduleDeliveryError(RuntimeError):
    def __init__(self, bucket: ErrorBucket, message: str):
        super().__init__(message)
        self.bucket = bucket


def _value(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def normalize_message_chain(message_chain: Any) -> list[dict]:
    """Accept one component or a list, and plain ``text`` components.

    Scheduler producers build simple text messages; the platform message chain
    needs a list of typed components (``Plain`` for text).
    """
    if isinstance(message_chain, str):
        message_chain = [{'type': 'Plain', 'text': message_chain}]
    elif isinstance(message_chain, dict):
        message_chain = [message_chain]
    normalized = []
    for component in message_chain or []:
        if isinstance(component, dict) and str(component.get('type', '')).lower() in {'text', 'plain'}:
            component = {**component, 'type': 'Plain', 'text': str(component.get('text') or '')}
        normalized.append(component)
    return normalized


class ScheduleDeliveryService:
    """Deliver a validated message through the normal platform service."""

    def __init__(self, ap: Any, *, monitoring_service: Any | None = None):
        self.ap = ap
        self.monitoring_service = monitoring_service or getattr(ap, 'monitoring_service', None)

    async def _bot(self, workspace_uuid: str, bot_uuid: str, execution_context: Any = None) -> Any:
        service = getattr(self.ap, 'bot_service', None)
        if service is not None and callable(getattr(service, 'get_bot', None)):
            bot = service.get_bot(workspace_uuid, bot_uuid, include_secret=False)
            return await bot if inspect.isawaitable(bot) else bot
        manager = getattr(self.ap, 'platform_mgr', None)
        if (
            manager is not None
            and execution_context is not None
            and callable(getattr(manager, 'find_runtime_bot', None))
        ):
            return manager.find_runtime_bot(execution_context, bot_uuid)
        return None

    async def deliver(
        self,
        workspace_uuid: str,
        bot_uuid: str,
        target_type: str,
        target_id: str,
        message_chain: Any,
        *,
        run_id: str | None = None,
        apply_policy: bool = True,
        processor: dict[str, Any] | None = None,
        agent_run_id: str | None = None,
        route_id: str | None = None,
    ) -> str | None:
        """Send one message to a conversation as the bot's own proactive message.

        The bot's outbound message policy (content filter, long text, forced
        delay) applies; the delivered text is written to the conversation's
        transcript and to monitoring under the ``group_x`` / ``person_x``
        session id real chats use.
        """
        message_chain = normalize_message_chain(message_chain)
        execution_context = await self._execution_context(workspace_uuid, bot_uuid)
        bot = await self._bot(workspace_uuid, bot_uuid, execution_context)
        if bot is None:
            raise ScheduleDeliveryError(ErrorBucket.PERMANENT_INVALID, 'bot_not_found')
        if _value(bot, 'enable', True) is False:
            raise ScheduleDeliveryError(ErrorBucket.SKIPPED, 'bot_disabled')
        if apply_policy:
            message_chain = await self._apply_policy(
                execution_context, bot_uuid, target_type, target_id, message_chain, route_id=route_id
            )
            if message_chain is None:
                raise ScheduleDeliveryError(ErrorBucket.SKIPPED, 'outbound_blocked')
        service = getattr(self.ap, 'bot_service', None)
        try:
            sender = getattr(service, 'send_message', None) if service is not None else None
            if callable(sender):
                result = sender(execution_context, bot_uuid, target_type, target_id, message_chain)
                if inspect.isawaitable(result):
                    result = await result
            else:
                runtime = bot
                adapter = getattr(runtime, 'adapter', runtime)
                result = adapter.send_message(target_type, str(target_id), message_chain)
                if inspect.isawaitable(result):
                    result = await result
        except ScheduleDeliveryError:
            raise
        except Exception as exc:
            raise ScheduleDeliveryError(_send_error_bucket(exc), str(exc)) from exc

        message_id = _value(result, 'id') or _value(result, 'message_id') if result is not None else None
        monitoring_id = await self._record(
            workspace_uuid,
            bot,
            target_type,
            target_id,
            message_chain,
            run_id=agent_run_id,
            message_id=message_id,
            processor=processor,
        )
        await self._write_transcript(
            workspace_uuid,
            bot_uuid,
            target_type,
            target_id,
            message_chain,
            schedule_run_uuid=run_id,
            agent_run_id=agent_run_id,
        )
        return message_id or monitoring_id

    async def _apply_policy(
        self,
        execution_context: Any,
        bot_uuid: str,
        target_type: str,
        target_id: str,
        message_chain: list[dict],
        *,
        route_id: str | None = None,
    ) -> list[dict] | None:
        """Run the bot's outbound policy; None means the content filter blocked it."""
        manager = getattr(self.ap, 'message_policy_mgr', None)
        if manager is None or not hasattr(execution_context, 'workspace_uuid'):
            return message_chain
        from langbot_plugin.api.entities.builtin.platform import message as platform_message

        from ..agent.schedule_event import build_schedule_event

        runtime = await manager.get_runtime(execution_context, bot_uuid, route_id=route_id)
        chain = platform_message.MessageChain.model_validate(message_chain)
        query = policy_query(
            execution_context,
            build_schedule_event(
                workspace_uuid=execution_context.workspace_uuid,
                task_uuid='',
                run_uuid='',
                task_name='',
                trigger_source='schedule',
                scheduled_for=None,
                timezone_name='UTC',
                instruction='-',
                bot_uuid=bot_uuid,
                target_type=target_type,
                target_id=target_id,
            ),
            runtime,
            adapter=getattr(self._runtime_bot(execution_context, bot_uuid), 'adapter', None),
        )
        prepared = await runtime.prepare_reply_chain(query, chain)
        return None if prepared is None else prepared.model_dump()

    def _runtime_bot(self, execution_context: Any, bot_uuid: str) -> Any:
        manager = getattr(self.ap, 'platform_mgr', None)
        find = getattr(manager, 'find_runtime_bot', None)
        return find(execution_context, bot_uuid) if callable(find) else None

    async def _write_transcript(
        self,
        workspace_uuid: str,
        bot_uuid: str,
        target_type: str,
        target_id: str,
        message_chain: Any,
        *,
        schedule_run_uuid: str | None,
        agent_run_id: str | None,
    ) -> None:
        """Record the proactive message so the next turn's history includes it."""
        manager = getattr(self.ap, 'persistence_mgr', None)
        if manager is None or not callable(getattr(manager, 'get_db_engine', None)):
            return
        from ..agent.runner.transcript_store import TranscriptStore
        from ..agent.schedule_event import conversation_id_for

        text = chain_text(message_chain)
        if not text:
            return
        try:
            await TranscriptStore(manager.get_db_engine()).append_transcript(
                transcript_id=None,
                event_id=f'schedule:{schedule_run_uuid}' if schedule_run_uuid else str(uuid.uuid4()),
                conversation_id=conversation_id_for(target_type, str(target_id)),
                role='assistant',
                bot_id=bot_uuid,
                workspace_id=workspace_uuid,
                content=text,
                content_json={'role': 'assistant', 'content': text},
                run_id=agent_run_id,
                metadata={'source': 'scheduler', 'schedule_run_uuid': schedule_run_uuid},
            )
        except Exception as exc:
            logger.warning('Failed to write scheduled message transcript: %s', type(exc).__name__)

    async def _record(
        self,
        workspace_uuid: str,
        bot: Any,
        target_type: str,
        target_id: str,
        message_chain: Any,
        *,
        run_id: str | None,
        message_id: str | None,
        processor: dict[str, Any] | None = None,
    ) -> str | None:
        recorder = self.monitoring_service
        if recorder is None or not callable(getattr(recorder, 'record_message', None)):
            return None
        from ..agent.schedule_event import conversation_id_for

        processor = processor or {}
        kwargs = {
            'bot_id': str(_value(bot, 'uuid', '')),
            'bot_name': str(_value(bot, 'name', _value(bot, 'uuid', ''))),
            'pipeline_id': str(processor.get('id') or 'schedule'),
            'pipeline_name': str(processor.get('name') or 'Scheduled task'),
            'message_content': message_chain,
            # Same id as the conversation's inbound messages (see _infer_reply_target).
            'session_id': conversation_id_for(target_type, str(target_id)),
            'role': 'assistant',
            'run_id': run_id,
            'handled_by': 'scheduler',
        }
        try:
            context = await self._execution_context(workspace_uuid, str(_value(bot, 'uuid', '')))
            result = recorder.record_message(context, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except TypeError:
            # Test doubles and older MonitoringService versions may accept a
            # tenant context as a positional argument only.
            result = recorder.record_message(workspace_uuid, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        return result if isinstance(result, str) else None

    async def _execution_context(self, workspace_uuid: str, bot_uuid: str) -> Any:
        from ..api.http.context import ExecutionContext, PrincipalContext, PrincipalType

        service = getattr(self.ap, 'workspace_service', None)
        binding = None
        if service is not None:
            getter = getattr(service, 'get_execution_binding', None)
            if callable(getter):
                binding = getter(workspace_uuid)
                binding = await binding if inspect.isawaitable(binding) else binding
            if binding is None and callable(getattr(service, 'get_local_execution_binding', None)):
                binding = service.get_local_execution_binding()
                binding = await binding if inspect.isawaitable(binding) else binding
        if binding is None:
            return workspace_uuid
        return ExecutionContext(
            instance_uuid=str(_value(binding, 'instance_uuid', 'local')),
            workspace_uuid=workspace_uuid,
            placement_generation=int(_value(binding, 'placement_generation', 1)),
            trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
            bot_uuid=bot_uuid or None,
        )


DeliveryService = ScheduleDeliveryService

__all__ = ['DeliveryService', 'ScheduleDeliveryError', 'ScheduleDeliveryService', 'chain_text', 'policy_query']
