"""Scheduled executor for workflow actions projected from workflow schedule triggers."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

from ..schedule.reconciler import WorkflowScheduleReconciler
from ..schedule.schemas import WorkflowActionSpec
from ..schedule.spi import ErrorBucket, ScheduledExecutionResult
from .entities import MessageContext


class WorkflowScheduledExecutor:
    """Execute a workflow when triggered by ``SchedulerEngine``."""

    def __init__(self, ap: Any):
        self.ap = ap

    async def _execution_context(self, workspace_uuid: str) -> Any:
        workspace_service = getattr(self.ap, 'workspace_service', None)
        getter = getattr(workspace_service, 'get_execution_binding', None) if workspace_service is not None else None
        if callable(getter):
            binding = getter(workspace_uuid)
            binding = await binding if inspect.isawaitable(binding) else binding
            if binding is not None:
                return binding
        return SimpleNamespace(
            instance_uuid=str(getattr(self.ap, 'instance_uuid', '') or 'local'),
            workspace_uuid=workspace_uuid,
            placement_generation=int(getattr(self.ap, 'placement_generation', 1) or 1),
            bot_uuid=None,
        )

    def _find_bot(self, workspace_uuid: str, bot_uuid: str) -> Any | None:
        platform_mgr = getattr(self.ap, 'platform_mgr', None)
        for bot in tuple(getattr(platform_mgr, 'bots', ()) or ()):
            entity = getattr(bot, 'bot_entity', None)
            if (
                getattr(bot, 'enable', False)
                and getattr(bot, 'workspace_uuid', None) == workspace_uuid
                and getattr(entity, 'uuid', None) == bot_uuid
            ):
                return bot
        return None

    async def execute(self, context: Any) -> ScheduledExecutionResult:
        try:
            spec = WorkflowActionSpec.model_validate(context.action_spec)
        except (TypeError, ValueError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='invalid_action_spec', error_message=str(exc)
            )

        workflow_service = getattr(self.ap, 'workflow_service', None)
        if workflow_service is None:
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='workflow_service_unavailable'
            )

        execution_context = await self._execution_context(context.workspace_uuid)
        workflow = await workflow_service.get_workflow(execution_context, spec.workflow_uuid)
        if workflow is None:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='workflow_not_found', error_code='workflow_not_found'
            )
        if not workflow.get('is_enabled', True):
            return ScheduledExecutionResult.failure(ErrorBucket.SKIPPED, reason='workflow_disabled')

        slot = (
            context.scheduled_for.isoformat()
            if hasattr(context.scheduled_for, 'isoformat')
            else str(context.scheduled_for or '')
        )

        if spec.bot_uuid:
            return await self._execute_via_bot(context, spec, workflow, slot)

        try:
            execution = await workflow_service.execute_workflow(
                execution_context,
                spec.workflow_uuid,
                trigger_type='schedule',
                message_context=MessageContext(
                    message_id=str(context.run_uuid or ''),
                    message_content='',
                    sender_id=f'schedule:{context.task_uuid}',
                    platform='schedule',
                    conversation_id=f'schedule:{context.task_uuid}',
                ),
                session_id=f'schedule:{context.task_uuid}',
                trigger_data={
                    'scheduled_at': slot,
                    'task_uuid': context.task_uuid,
                    'run_uuid': context.run_uuid,
                },
                start=spec.start_step_id,
            )
        except ValueError as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='workflow_invalid', error_message=str(exc)
            )
        except Exception as exc:  # noqa: BLE001 - scheduler classifies workflow runtime errors
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='workflow_failed', error_message=str(exc)
            )

        if isinstance(execution, dict) and execution.get('status') == 'failed':
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE,
                reason='workflow_failed',
                error_message=str(execution.get('error') or 'Workflow execution failed'),
            )
        summary = None
        if isinstance(execution, tuple) and execution and execution[0]:
            summary = f'workflow execution {execution[0]}'
        elif isinstance(execution, dict) and execution.get('uuid'):
            summary = f'workflow execution {execution["uuid"]}'
        return ScheduledExecutionResult.success(summary)

    async def _execute_via_bot(
        self, context: Any, spec: WorkflowActionSpec, workflow: dict[str, Any], slot: str
    ) -> ScheduledExecutionResult:
        bot = self._find_bot(context.workspace_uuid, str(spec.bot_uuid))
        if bot is None:
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='bot_unavailable', error_code='bot_unavailable'
            )

        targets = list(spec.targets or [])
        repository = getattr(getattr(self.ap, 'scheduler_mgr', None), 'repository', None)
        if targets and repository is not None:
            try:
                await WorkflowScheduleReconciler(repository).fan_out_targets(
                    context.workspace_uuid, context.run_uuid, targets
                )
            except Exception:  # noqa: BLE001 - best-effort target ledger initialization
                pass

        if not targets:
            try:
                await bot._run_event_delivery(
                    bot.run_triggered_workflow,
                    workflow,
                    'schedule',
                    {'scheduled_at': slot, 'task_uuid': context.task_uuid, 'run_uuid': context.run_uuid},
                    target=None,
                    start=spec.start_step_id,
                )
            except Exception as exc:  # noqa: BLE001 - scheduler classifies delivery errors
                return ScheduledExecutionResult.failure(
                    ErrorBucket.DELIVERY_UNKNOWN, reason='workflow_delivery_failed', error_message=str(exc)
                )
            return ScheduledExecutionResult.success(f'workflow {spec.workflow_uuid} executed')

        succeeded = 0
        failed_errors: list[str] = []
        record_target = getattr(repository, 'record_target', None) if repository is not None else None
        for index, raw_target in enumerate(targets):
            target_type = str(raw_target.get('type') or raw_target.get('target_type') or '')
            target_id = str(raw_target.get('id') or raw_target.get('target_id') or '')
            normalized = {'type': target_type, 'id': target_id}
            try:
                await bot._run_event_delivery(
                    bot.run_triggered_workflow,
                    workflow,
                    'schedule',
                    {
                        'target': normalized,
                        'scheduled_at': slot,
                        'task_uuid': context.task_uuid,
                        'run_uuid': context.run_uuid,
                    },
                    target=normalized,
                    start=spec.start_step_id,
                )
                succeeded += 1
                if callable(record_target):
                    res = record_target(
                        context.workspace_uuid,
                        context.run_uuid,
                        index,
                        target_type=target_type,
                        target_id=target_id,
                        status='completed',
                    )
                    if inspect.isawaitable(res):
                        await res
            except Exception as exc:  # noqa: BLE001 - isolate per-target failures
                failed_errors.append(f'{target_type}:{target_id}: {exc}')
                if callable(record_target):
                    res = record_target(
                        context.workspace_uuid,
                        context.run_uuid,
                        index,
                        target_type=target_type,
                        target_id=target_id,
                        status='failed',
                        error_message=str(exc)[:1000],
                    )
                    if inspect.isawaitable(res):
                        await res

        if not failed_errors:
            return ScheduledExecutionResult.success(
                f'workflow {spec.workflow_uuid}: {succeeded}/{len(targets)} targets'
            )
        if succeeded > 0:
            return ScheduledExecutionResult(
                status='completed',
                status_reason='partial_target_failure',
                result_summary=f'workflow {spec.workflow_uuid}: {succeeded}/{len(targets)} targets succeeded',
                error_message='; '.join(failed_errors)[:2000],
            )
        return ScheduledExecutionResult.failure(
            ErrorBucket.DELIVERY_UNKNOWN,
            reason='workflow_delivery_failed',
            error_message='; '.join(failed_errors)[:2000],
        )


__all__ = ['WorkflowScheduledExecutor']
