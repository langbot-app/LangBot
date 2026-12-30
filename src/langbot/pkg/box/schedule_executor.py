"""Scheduled execution adapter for scripts running inside Box."""

from __future__ import annotations

import inspect
import re
import shlex
from typing import Any, Mapping, Protocol

from langbot_plugin.box.errors import (
    BoxBackendUnavailableError,
    BoxCapacityExceededError,
    BoxError,
    BoxExecutionInterruptedError,
    BoxExecutionOutcomeUnknownError,
    BoxReadinessError,
    BoxRuntimeUnavailableError,
    BoxStalePlacementError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxExecutionStatus

from ..api.http.context import ExecutionContext
from .binding import BoxScope
from ..schedule.schemas import BoxScriptActionSpec
from ..schedule.spi import ErrorBucket, ScheduledExecutionContext, ScheduledExecutionResult

_SAFE_REF = re.compile(r'^[A-Za-z0-9_.:/-]{1,256}$')


def _value(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


class ScheduleDelivery(Protocol):
    """The only platform capability needed to deliver a script's output."""

    async def deliver(
        self,
        workspace_uuid: str,
        bot_uuid: str,
        target_type: str,
        target_id: str,
        message_chain: dict[str, str],
        *,
        run_id: str,
    ) -> str | None: ...


class BoxScriptScheduledExecutor:
    """Run a validated script through ``BoxService.execute_in_context``."""

    def __init__(self, ap: Any, *, delivery_service: ScheduleDelivery, box_service: Any | None = None):
        self.ap = ap
        self.box = box_service or getattr(ap, 'box_service', None)
        self.delivery = delivery_service

    async def _execution_context(self, workspace_uuid: str) -> Any:
        service = getattr(self.ap, 'workspace_service', None)
        getter = getattr(service, 'get_execution_binding', None) if service is not None else None
        binding = getter(workspace_uuid) if callable(getter) else None
        binding = await binding if inspect.isawaitable(binding) else binding
        if binding is None:
            instance_uuid = str(getattr(self.ap, 'instance_uuid', '') or 'local')
            generation = int(getattr(self.ap, 'placement_generation', 1) or 1)
        else:
            instance_uuid = str(_value(binding, 'instance_uuid', 'local'))
            generation = int(_value(binding, 'placement_generation', 1) or 1)
        return ExecutionContext(
            instance_uuid=instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=generation,
        )

    @staticmethod
    def _command(spec: Any) -> str:
        if spec.language == 'bash':
            return f'bash -lc {shlex.quote(spec.script_body)}'
        return f'python -c {shlex.quote(spec.script_body)}'

    @staticmethod
    def _policy(spec: Any) -> dict[str, Any]:
        policy = dict(spec.output_policy or {})
        mode = policy.get('mode', 'none')
        condition = policy.get('condition', 'always')
        if mode not in {'none', 'bot_target'}:
            raise ValueError('output_policy.mode must be none or bot_target')
        if condition not in {'always', 'on_failure', 'on_non_empty'}:
            raise ValueError('output_policy.condition is invalid')
        if mode == 'bot_target':
            target = policy.get('target')
            if not policy.get('bot_uuid') or not isinstance(target, Mapping):
                raise ValueError('bot_uuid and target are required for bot_target output')
            if not target.get('target_type') and not target.get('type'):
                raise ValueError('output target type is required')
            if not target.get('target_id') and not target.get('id'):
                raise ValueError('output target id is required')
        return policy

    async def _secret_env(self, refs: list[str]) -> dict[str, str]:
        env: dict[str, str] = {}
        resolver = getattr(self.ap, 'secret_resolver', None) or getattr(self.ap, 'secret_service', None)
        resolve = getattr(resolver, 'resolve', None) if resolver is not None else None
        if refs and not callable(resolve):
            raise ValueError('secret resolver is unavailable')
        for index, reference in enumerate(refs):
            if not _SAFE_REF.fullmatch(reference):
                raise ValueError('secret_refs contains an invalid reference')
            value = resolve(reference)
            value = await value if inspect.isawaitable(value) else value
            if value is None:
                raise ValueError(f'secret reference is unavailable: {reference}')
            env[f'LANGBOT_SECRET_REF_{index}'] = str(value)
        return env

    @staticmethod
    def _summary(result: Any) -> tuple[bool, str, str]:
        status = _value(result, 'status')
        status_value = getattr(status, 'value', status)
        stdout = str(_value(result, 'stdout', '') or '')
        stderr = str(_value(result, 'stderr', '') or '')
        exit_code = _value(result, 'exit_code')
        ok = bool(_value(result, 'ok', status_value == 'completed' and exit_code == 0))
        return ok and status_value != BoxExecutionStatus.TIMED_OUT.value, stdout, stderr

    async def _deliver(self, context: ScheduledExecutionContext, policy: dict[str, Any], text: str) -> None:
        if policy.get('mode', 'none') != 'bot_target':
            return
        target = policy['target']
        target_type = target.get('target_type') or target.get('type')
        target_id = target.get('target_id') or target.get('id')
        await self.delivery.deliver(
            context.workspace_uuid,
            str(policy['bot_uuid']),
            str(target_type),
            str(target_id),
            {'type': 'text', 'text': text[:4000]},
            run_id=context.run_uuid,
        )

    async def execute(self, context: ScheduledExecutionContext) -> ScheduledExecutionResult:
        try:
            spec = BoxScriptActionSpec.model_validate(context.action_spec)
            policy = self._policy(spec)
        except (TypeError, ValueError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='invalid_action_spec', error_message=str(exc)
            )

        box = self.box
        if box is None or not bool(getattr(box, 'enabled', False)):
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMISSION_DENIED, reason='box_disabled', error_code='box_disabled'
            )
        if hasattr(box, 'available') and not bool(getattr(box, 'available')):
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='box_unavailable', error_code='box_unavailable'
            )

        try:
            env = await self._secret_env(spec.secret_refs)
            execution = await self._execution_context(context.workspace_uuid)
            scope = BoxScope.for_script(execution, context.task_uuid)
            payload: dict[str, Any] = {
                'session_id': scope.logical_id(),
                'cmd': self._command(spec),
                'timeout_sec': max(1, min(int(context.timeout_seconds), 3600)),
                'workdir': '/workspace',
                'env': env,
            }
            execute = getattr(box, 'execute_in_context', None)
            if not callable(execute):
                raise BoxRuntimeUnavailableError('BoxService does not support internal execution')
            result = execute(execution, payload)
            result = await result if inspect.isawaitable(result) else result
        except (
            BoxCapacityExceededError,
            BoxBackendUnavailableError,
            BoxRuntimeUnavailableError,
            BoxReadinessError,
        ) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='box_unavailable', error_message=str(exc)
            )
        except (BoxValidationError, ValueError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='invalid_box_request', error_message=str(exc)
            )
        except BoxStalePlacementError as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMISSION_DENIED, reason='stale_placement', error_message=str(exc)
            )
        except (
            BoxExecutionInterruptedError,
            BoxExecutionOutcomeUnknownError,
            TimeoutError,
            ConnectionError,
            OSError,
        ) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.DELIVERY_UNKNOWN,
                reason='timeout' if isinstance(exc, TimeoutError) else 'delivery_unknown',
                error_code='timeout' if isinstance(exc, TimeoutError) else None,
                error_message=str(exc),
            )
        except BoxError as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='box_error', error_message=str(exc)
            )
        except Exception as exc:  # noqa: BLE001 - adapter classifies Box failures
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='box_error', error_message=str(exc)
            )

        ok, stdout, stderr = self._summary(result)
        timed_out = _value(result, 'status') in {BoxExecutionStatus.TIMED_OUT, BoxExecutionStatus.TIMED_OUT.value}
        summary = (stdout or stderr).strip()[:4000]
        should_deliver = policy.get('mode', 'none') == 'bot_target' and (
            policy.get('condition', 'always') == 'always'
            or (policy.get('condition') == 'on_failure' and (not ok or timed_out))
            or (policy.get('condition') == 'on_non_empty' and bool(stdout.strip()))
        )
        if should_deliver:
            try:
                await self._deliver(context, policy, summary or ('Scheduled script failed.' if not ok else ''))
            except Exception as exc:  # noqa: BLE001 - delivery must be classified
                bucket = getattr(exc, 'bucket', ErrorBucket.DELIVERY_UNKNOWN)
                if bucket == ErrorBucket.TEMPORARY_UNAVAILABLE:
                    bucket = ErrorBucket.DELIVERY_UNKNOWN
                return ScheduledExecutionResult.failure(
                    bucket,
                    reason='output_delivery_failed',
                    result_summary=summary,
                    error_message=str(exc),
                )
        if timed_out:
            return ScheduledExecutionResult.failure(
                ErrorBucket.DELIVERY_UNKNOWN, reason='timeout', result_summary=summary
            )
        if not ok:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID,
                reason='script_failed',
                result_summary=summary,
                error_message=stderr[:4000],
            )
        return ScheduledExecutionResult.success(summary or None)


__all__ = ['BoxScriptScheduledExecutor']
