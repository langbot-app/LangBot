"""Agent adapter for the scheduler SPI."""

from __future__ import annotations

import datetime as dt
import inspect
from typing import Any

from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot_plugin.api.entities.builtin.runner.input import AgentInput

from .runner.host_models import AgentBinding, AgentEventEnvelope, BindingScope
from ..schedule.schemas import AgentActionSpec
from ..schedule.spi import ErrorBucket, ScheduledExecutionContext, ScheduledExecutionResult
from ..platform.schedule_delivery import ScheduleDeliveryError, ScheduleDeliveryService


def _value(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


class AgentScheduledExecutor:
    def __init__(
        self,
        ap: Any | None = None,
        *,
        agent_service: Any | None = None,
        orchestrator: Any | None = None,
        runner: Any | None = None,
        delivery_service: ScheduleDeliveryService | None = None,
    ):
        self.ap = ap
        self.agent_service = agent_service or getattr(ap, 'agent_service', None)
        self.orchestrator = orchestrator or getattr(ap, 'agent_run_orchestrator', None)
        self.runner = runner
        self.delivery = delivery_service or ScheduleDeliveryService(ap)

    async def _agent(self, workspace_uuid: str, agent_uuid: str) -> Any:
        service = self.agent_service
        if service is None or not callable(getattr(service, 'get_agent', None)):
            return None
        result = service.get_agent(workspace_uuid, agent_uuid)
        return await result if inspect.isawaitable(result) else result

    @staticmethod
    def _binding(agent: Any, agent_uuid: str) -> AgentBinding:
        config = _value(agent, 'config', {}) or {}
        runner_id = _value(agent, 'runner_id') or config.get('runner_id') or config.get('runner', {}).get('id')
        if not runner_id:
            runner_id = _value(agent, 'component_ref')
        if not runner_id:
            raise ValueError('agent has no runner')
        runner_config = config.get('runner_config', {}) if isinstance(config, dict) else {}
        return AgentBinding(
            binding_id=f'schedule_{agent_uuid}',
            scope=BindingScope(scope_type='agent', scope_id=agent_uuid),
            event_types=['schedule.triggered'],
            runner_id=runner_id,
            runner_config=runner_config,
            agent_id=agent_uuid,
            processor_id=agent_uuid,
            processor_type='agent',
        )

    @staticmethod
    def _event(context: ScheduledExecutionContext, spec: AgentActionSpec) -> AgentEventEnvelope:
        return AgentEventEnvelope(
            event_id=f'schedule:{context.run_uuid}',
            event_type='schedule.triggered',
            event_time=int(dt.datetime.now(dt.timezone.utc).timestamp()),
            source='scheduler',
            bot_id=spec.response_delivery.bot_uuid,
            workspace_id=context.workspace_uuid,
            conversation_id=(
                spec.response_delivery.target.target_id
                if spec.conversation_mode == 'target_session' and spec.response_delivery.target
                else f'schedule:{context.task_uuid}'
            ),
            input=AgentInput(text=spec.prompt_template),
            delivery=DeliveryContext(
                surface='scheduler',
                automatic_reply=False,
                supports_streaming=False,
                reply_target=(spec.response_delivery.target.model_dump() if spec.response_delivery.target else None),
            ),
            data={
                'origin_schedule_task_uuid': context.origin_schedule_task_uuid or context.task_uuid,
                'trigger_depth': context.trigger_depth,
                'artifact_ids': list(spec.artifact_ids),
            },
        )

    async def _invoke(
        self, event: AgentEventEnvelope, binding: AgentBinding, context: ScheduledExecutionContext
    ) -> Any:
        callable_runner = self.runner
        if callable_runner is not None:
            result = callable_runner(event, binding, context)
        else:
            if self.orchestrator is None or not callable(getattr(self.orchestrator, 'run', None)):
                raise RuntimeError('agent orchestrator is unavailable')
            result = self.orchestrator.run(event, binding)
        if inspect.isawaitable(result):
            return await result
        if hasattr(result, '__aiter__'):
            items = []
            async for item in result:
                items.append(item)
            return items
        return result

    @staticmethod
    def _text(result: Any) -> str:
        if result is None:
            return ''
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            for key in ('text', 'content', 'response', 'result_summary'):
                if result.get(key) is not None:
                    return str(result[key])
            return ''
        if isinstance(result, (list, tuple)):
            return ''.join(AgentScheduledExecutor._text(item) for item in result)
        return str(getattr(result, 'text', None) or getattr(result, 'content', None) or result)

    @staticmethod
    def _sent_targets(result: Any) -> set[tuple[str, str, str]]:
        values = _value(result, 'sent_targets', []) or []
        found = set()
        for item in values:
            if isinstance(item, dict):
                found.add(
                    (str(item.get('bot_uuid', '')), str(item.get('target_type', '')), str(item.get('target_id', '')))
                )
            elif isinstance(item, (tuple, list)) and len(item) >= 3:
                found.add(tuple(map(str, item[:3])))
        return found

    async def _deliver_failure(
        self,
        context: ScheduledExecutionContext,
        spec: AgentActionSpec,
        result: Any,
    ) -> None:
        delivery = spec.response_delivery
        if delivery.mode != 'bot_target' or delivery.condition not in {'always', 'on_failure'}:
            return
        if delivery.target is None or not delivery.bot_uuid:
            return
        target_key = (delivery.bot_uuid, delivery.target.target_type, delivery.target.target_id)
        if target_key in self._sent_targets(result):
            return
        try:
            await self.delivery.deliver(
                context.workspace_uuid,
                target_key[0],
                target_key[1],
                target_key[2],
                {'type': 'text', 'text': 'Scheduled agent execution failed.'},
                run_id=context.run_uuid,
            )
        except Exception:
            # The original agent failure remains the result even when the
            # failure notification cannot be delivered.
            return

    async def execute(self, context: ScheduledExecutionContext) -> ScheduledExecutionResult:
        try:
            spec = AgentActionSpec.model_validate(context.action_spec)
        except (ValueError, TypeError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='invalid_action_spec', error_message=str(exc)
            )

        result: Any = None
        try:
            agent = await self._agent(context.workspace_uuid, spec.agent_uuid)
            if agent is None:
                await self._deliver_failure(context, spec, result)
                return ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID, reason='agent_not_found')
            binding = self._binding(agent, spec.agent_uuid)
            result = await self._invoke(self._event(context, spec), binding, context)
            text = self._text(result).strip()
            run_id = _value(result, 'agent_run_id') or _value(result, 'run_id') or _value(result, 'id')
            delivery = spec.response_delivery
            should_deliver = delivery.mode == 'bot_target' and delivery.target is not None
            if delivery.condition == 'on_non_empty':
                should_deliver = should_deliver and bool(text) and text != '[NO_REPLY]'
            elif delivery.condition == 'on_failure':
                should_deliver = False
            target_key = (
                (delivery.bot_uuid or '', delivery.target.target_type, delivery.target.target_id)
                if delivery.target
                else None
            )
            if should_deliver and target_key in self._sent_targets(result):
                should_deliver = False
            message_id = None
            if should_deliver and target_key:
                try:
                    message_id = await self.delivery.deliver(
                        context.workspace_uuid,
                        target_key[0],
                        target_key[1],
                        target_key[2],
                        {'type': 'text', 'text': text},
                        run_id=context.run_uuid,
                    )
                except ScheduleDeliveryError as exc:
                    return ScheduledExecutionResult.failure(
                        exc.bucket, reason=str(exc), result_summary=text, agent_run_id=run_id
                    )
            return ScheduledExecutionResult.success(
                text or None,
                agent_run_id=run_id,
                monitoring_message_id=message_id,
            )
        except Exception as exc:
            await self._deliver_failure(context, spec, result)
            return ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='agent_execution_failed', error_message=str(exc)
            )


__all__ = ['AgentScheduledExecutor']
