"""Scheduled executor for workflow actions projected from workflow schedule triggers."""

from __future__ import annotations

import inspect
import json
from typing import Any

from ..agent.schedule_executor import resolve_schedule_plugin
from ..schedule.reconciler import WorkflowScheduleReconciler
from ..schedule.schemas import WorkflowActionSpec
from ..schedule.spi import ErrorBucket, MemberSandboxResolver, ScheduledExecutionResult
from .entities import MessageContext
from .receipts import WorkflowExecutionFailedError, hide, plain_text, secret_settings
from .runtime import WorkflowRuntime


class WorkflowScheduledExecutor:
    """Execute a workflow when triggered by ``SchedulerEngine``."""

    def __init__(self, ap: Any, *, member_sandbox: MemberSandboxResolver | None = None):
        self.ap = ap
        self.member_sandbox = member_sandbox

    async def _execution_context(self, workspace_uuid: str) -> Any:
        workflow_service = getattr(self.ap, 'workflow_service', None)
        builder = (
            getattr(workflow_service, 'execution_context_for_workspace', None) if workflow_service is not None else None
        )
        if callable(builder):
            ctx = builder(workspace_uuid)
            ctx = await ctx if inspect.isawaitable(ctx) else ctx
            if ctx is not None:
                return ctx
        return workspace_uuid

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

        slot = (
            context.scheduled_for.isoformat()
            if hasattr(context.scheduled_for, 'isoformat')
            else str(context.scheduled_for or '')
        )

        if spec.input_text is not None:
            return await self._message_run(context, spec, workflow, execution_context)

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

    async def _message_run(self, context, spec, workflow, execution_context):
        """Run a saved message flow in a private schedule session. Collect only its text replies."""
        from .triggers import derive_triggers

        if spec.expected_updated_at is not None and workflow.get('updated_at') != spec.expected_updated_at:
            return ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID, reason='workflow_changed')
        graph = workflow['graph']
        starts = [t['start'] for t in derive_triggers(graph) if t.get('type') == 'message']
        if len(starts) != 1:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='workflow_message_start_required'
            )
        runtime = None
        if spec.sandbox_scope or spec.sandbox_group:
            try:
                if spec.sandbox_group:
                    if not context.is_member_task or self.member_sandbox is None:
                        raise PermissionError('Member sandbox unavailable')
                    scope = await self.member_sandbox(context, spec.sandbox_group)
                else:
                    scope = (await resolve_schedule_plugin(self.ap, context, spec.sandbox_scope)).sandbox_scope
            except PermissionError:
                return ScheduledExecutionResult.failure(ErrorBucket.PERMISSION_DENIED, reason='sandbox_scope_denied')
            runtime = WorkflowRuntime(execution_context, sandbox_scope=scope)
        session = f'schedule:{context.task_uuid}'
        service = self.ap.workflow_service
        secrets = list(secret_settings(graph).values())
        try:
            execution_id, runtime = await service.execute_workflow(
                execution_context,
                spec.workflow_uuid,
                trigger_type='schedule',
                message_context=MessageContext(
                    message_id=str(context.run_uuid),
                    message_content=spec.input_text,
                    sender_id=session,
                    platform='schedule',
                    conversation_id=session,
                ),
                session_id=session,
                runtime=runtime,
                graph=graph,
                start=starts[0],
            )
            output = hide('\n'.join(filter(None, map(plain_text, runtime.replies))).strip(), secrets)
        except WorkflowExecutionFailedError as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID,
                reason='workflow_failed',
                result_summary=json.dumps({'execution_uuid': exc.execution_id, 'workflow_uuid': spec.workflow_uuid}),
            )
        except Exception:
            # An action may already have run. Do not replay it on an ambiguous receipt.
            return ScheduledExecutionResult.failure(ErrorBucket.DELIVERY_UNKNOWN, reason='workflow_receipt_unknown')
        receipt = {
            'workflow_uuid': spec.workflow_uuid,
            'execution_uuid': execution_id,
            'output': output[:4000],
            'truncated': len(output) > 4000,
        }
        receipt.update(step_count=runtime.step_count, steps=hide(runtime.step_summaries, secrets))
        return ScheduledExecutionResult.success(json.dumps(receipt, ensure_ascii=False, separators=(',', ':')))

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
