"""Scheduled executor for plugin-owned callback handlers."""

from __future__ import annotations

import inspect
import importlib
from typing import Any

from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError, ConnectionClosedError

from .errors import PluginRuntimeNotConnectedError


def _schedule_types():
    spi = importlib.import_module('langbot.pkg.schedule.spi')
    return spi.ErrorBucket, spi.ScheduledExecutionResult


class PluginScheduledExecutor:
    def __init__(self, ap: Any):
        self.ap = ap

    async def _binding(self, installation_uuid: str, workspace_uuid: str):
        connector = getattr(self.ap, 'plugin_connector', None)
        states = getattr(connector, '_known_desired_states', {}) if connector is not None else {}
        state = states.get(installation_uuid)
        if state is not None:
            binding = getattr(state, 'binding', None)
            if binding is not None and binding.workspace_uuid == workspace_uuid:
                return binding, bool(getattr(state, 'enabled', True))
        getter = getattr(connector, 'get_installation_binding', None) if connector is not None else None
        if callable(getter):
            result = getter(workspace_uuid, installation_uuid)
            result = await result if inspect.isawaitable(result) else result
            if result is not None:
                return result, True
        return None, None

    async def _mark_needs_rebind(self, context: Any, reason: str) -> None:
        repository = getattr(getattr(self.ap, 'scheduler_mgr', None), 'repository', None)
        updater = getattr(repository, 'update_task', None)
        if callable(updater):
            result = updater(context.workspace_uuid, context.task_uuid, status='needs_rebind')
            if inspect.isawaitable(result):
                await result
        notifier = getattr(getattr(self.ap, 'scheduler_mgr', None), 'alert_notifier', None)
        if callable(notifier):
            result = notifier(
                context.workspace_uuid,
                'needs_rebind',
                {
                    'task_uuid': context.task_uuid,
                    'handler_key': context.action_spec.get('handler_key'),
                    'reason': reason,
                },
            )
            if inspect.isawaitable(result):
                await result

    async def execute(self, context: Any):
        ErrorBucket, ScheduledExecutionResult = _schedule_types()
        try:
            raw_spec = dict(context.action_spec or {})
            if raw_spec.get('type') != 'plugin_handler':
                raise ValueError('action_spec.type must be plugin_handler')
            installation_uuid = str(raw_spec.get('installation_uuid') or '').strip()
            handler_key = str(raw_spec.get('handler_key') or '').strip()
            if not installation_uuid or not handler_key:
                raise ValueError('installation_uuid and handler_key are required')
            spec = type(
                'PluginHandlerSpec',
                (),
                {
                    'installation_uuid': installation_uuid,
                    'handler_key': handler_key,
                    'payload': raw_spec.get('payload') if isinstance(raw_spec.get('payload'), dict) else {},
                },
            )()
        except (TypeError, ValueError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='invalid_action_spec', error_message=str(exc)
            )
        binding, enabled = await self._binding(spec.installation_uuid, context.workspace_uuid)
        if binding is None:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='plugin_uninstalled', error_code='plugin_uninstalled'
            )
        if not enabled:
            return ScheduledExecutionResult.failure(ErrorBucket.SKIPPED, reason='plugin_disabled')
        connector = getattr(self.ap, 'plugin_connector', None)
        dispatch = getattr(connector, 'trigger_scheduled_task', None)
        if not callable(dispatch):
            return ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE, reason='runtime_disconnected')
        try:
            result = dispatch(
                binding,
                task_uuid=context.task_uuid,
                run_uuid=context.run_uuid,
                occurrence_key=context.occurrence_key,
                handler_key=spec.handler_key,
                payload=spec.payload,
                trigger_source=context.trigger_source,
                scheduled_for=context.scheduled_for,
                attempt=context.attempt,
                timeout=context.timeout_seconds,
            )
            result = await result if inspect.isawaitable(result) else result
        except ActionCallTimeoutError:
            return ScheduledExecutionResult.failure(
                ErrorBucket.DELIVERY_UNKNOWN, reason='timeout', error_code='timeout'
            )
        except ActionCallError as exc:
            message = str(exc)
            if 'handler not found' in message or 'handler_key' in message:
                await self._mark_needs_rebind(context, message)
                return ScheduledExecutionResult.failure(
                    ErrorBucket.PERMANENT_INVALID, reason='needs_rebind', error_code='needs_rebind'
                )
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='runtime_error', error_message=message
            )
        except PluginRuntimeNotConnectedError:
            return ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE, reason='runtime_disconnected')
        except (ConnectionClosedError, ConnectionError, OSError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='runtime_disconnected', error_message=str(exc)
            )
        except Exception as exc:  # noqa: BLE001 - scheduler classifies runtime failures
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='runtime_error', error_message=str(exc)
            )
        if isinstance(result, dict):
            return ScheduledExecutionResult.success(summary=str(result.get('result') or '') or None)
        return ScheduledExecutionResult.success(summary=str(result) if result is not None else None)


__all__ = ['PluginScheduledExecutor']
