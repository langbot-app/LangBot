"""Platform delivery used by scheduled-task executors.

The service accepts only tenant-scoped identifiers and keeps platform-specific
lookups behind the existing BotService/PlatformManager seams.
"""

from __future__ import annotations

import inspect
from typing import Any

from ..schedule.spi import ErrorBucket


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
    ) -> str | None:
        message_chain = normalize_message_chain(message_chain)
        execution_context = await self._execution_context(workspace_uuid, bot_uuid)
        bot = await self._bot(workspace_uuid, bot_uuid, execution_context)
        if bot is None:
            raise ScheduleDeliveryError(ErrorBucket.PERMANENT_INVALID, 'bot_not_found')
        if _value(bot, 'enable', True) is False:
            raise ScheduleDeliveryError(ErrorBucket.SKIPPED, 'bot_disabled')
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
            response = getattr(exc, 'response', None)
            status = getattr(exc, 'status_code', getattr(exc, 'status', getattr(response, 'status_code', None)))
            if isinstance(status, int) and status >= 500:
                bucket = ErrorBucket.TEMPORARY_UNAVAILABLE
            elif isinstance(exc, (TimeoutError,)):  # delivery may have happened
                bucket = ErrorBucket.DELIVERY_UNKNOWN
            elif isinstance(exc, (ConnectionError, OSError)):
                bucket = ErrorBucket.TEMPORARY_UNAVAILABLE
            else:
                bucket = ErrorBucket.DELIVERY_UNKNOWN
            raise ScheduleDeliveryError(bucket, str(exc)) from exc

        message_id = _value(result, 'id') or _value(result, 'message_id') if result is not None else None
        await self._record(
            workspace_uuid,
            bot,
            target_type,
            target_id,
            message_chain,
            run_id=run_id,
            message_id=message_id,
        )
        return message_id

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
    ) -> None:
        recorder = self.monitoring_service
        if recorder is None or not callable(getattr(recorder, 'record_message', None)):
            return
        kwargs = {
            'bot_id': str(_value(bot, 'uuid', '')),
            'bot_name': str(_value(bot, 'name', _value(bot, 'uuid', ''))),
            'pipeline_id': 'schedule',
            'pipeline_name': 'Scheduled task',
            'message_content': message_chain,
            'session_id': f'{target_type}:{target_id}',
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
                await result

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

__all__ = ['DeliveryService', 'ScheduleDeliveryError', 'ScheduleDeliveryService']
