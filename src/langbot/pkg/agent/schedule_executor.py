"""Agent adapter for the scheduler SPI."""

from __future__ import annotations

from functools import partial
import hashlib
import inspect
from typing import Any

from ..api.application.plugin_permissions import installation_request, load_schedule_installation
from ..storage.artifact_references import InputHold
from ..storage.artifacts import InputBindingDenied, input_binding
from .runner.run_inputs import InputGrant
from .runner.config_resolver import RunnerConfigResolver
from .runner.host_models import AgentBinding, AgentEventEnvelope, BindingScope, ResourcePolicy
from .schedule_event import ScheduledRunObserver, build_schedule_event, is_skip
from ..schedule.schemas import AgentActionSpec
from ..schedule.spi import (
    ErrorBucket,
    MemberSandboxResolver,
    SchedulePlugin,
    ScheduledExecutionContext,
    ScheduledExecutionResult,
)
from ..platform.schedule_delivery import ScheduleDeliveryError, ScheduleDeliveryService


def _value(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


async def resolve_schedule_plugin(ap, context: ScheduledExecutionContext, scope: str | None) -> SchedulePlugin:
    """Return the callback owner and optional host-only Box identity from one grant snapshot."""
    kind, installation = context.author
    if kind != 'plugin' or not context.workspace_uuid:
        raise PermissionError('A plugin schedule requires a trusted installation')
    setting, grants = await load_schedule_installation(ap, context.workspace_uuid, installation)
    if not setting.enabled or setting.tombstoned_at or 'schedule.create' not in grants['workspace_operations']:
        raise PermissionError('Schedule permission unavailable')
    return assignment_plugin(context.workspace_uuid, installation, scope, setting, grants)


def assignment_plugin(workspace_uuid, installation, scope, setting, grants) -> SchedulePlugin:
    """Keep a plugin's approved directory stable across scheduled and direct assignments."""
    owner = f'{setting.plugin_author}/{setting.plugin_name}'
    operations = frozenset(grants['workspace_operations'])
    if scope is None:
        return SchedulePlugin(owner, installation_uuid=installation, workspace_operations=operations)
    if 'schedule.sandbox' not in grants['capabilities']:
        raise PermissionError('Scheduled sandbox permission unavailable')
    # The label is local to one installation. Never accept a Box ID from the caller.
    identity = f'{workspace_uuid}\0{installation}\0{scope}'
    tools = grants.get('delegated_tools', {}) if 'schedule.plugin_tools' in grants['capabilities'] else {}
    sandbox = 'scheduled-' + hashlib.sha256(identity.encode()).hexdigest()
    return SchedulePlugin(owner, sandbox, tools, installation, operations)


class AgentScheduledExecutor:
    def __init__(
        self,
        ap: Any | None = None,
        *,
        agent_service: Any | None = None,
        orchestrator: Any | None = None,
        runner: Any | None = None,
        delivery_service: ScheduleDeliveryService | None = None,
        conversation_executor: Any | None = None,
        member_sandbox: MemberSandboxResolver | None = None,
        bind_agent_run=None,
    ):
        self.ap = ap
        self.agent_service = agent_service or getattr(ap, 'agent_service', None)
        self.orchestrator = orchestrator or getattr(ap, 'agent_run_orchestrator', None)
        self.runner = runner
        self.delivery = delivery_service or ScheduleDeliveryService(ap)
        # Runs whose answer goes to a bot conversation use the conversation path.
        self.conversation_executor = conversation_executor
        self.member_sandbox = member_sandbox
        self.bind_agent_run = bind_agent_run

    async def _agent(self, workspace_uuid: str, agent_uuid: str) -> Any:
        service = self.agent_service
        if service is None or not callable(getattr(service, 'get_agent', None)):
            return None
        result = service.get_agent(workspace_uuid, agent_uuid)
        return await result if inspect.isawaitable(result) else result

    @staticmethod
    def _binding(
        agent: Any, agent_uuid: str, requested_tools: list[str] | None = None, *, member: bool = False
    ) -> AgentBinding:
        config = _value(agent, 'config', {}) or {}
        runner_id = _value(agent, 'runner_id') or config.get('runner_id') or config.get('runner', {}).get('id')
        if not runner_id:
            runner_id = _value(agent, 'component_ref')
        if not runner_id:
            raise ValueError('agent has no runner')
        runner_config = config.get('runner_config', {}) if isinstance(config, dict) else {}
        if config.get('runner', {}).get('id') and 'runner_config' in config:
            # Agent configs store a map by Runner ID. Pass only the selected
            # entry or a real Runner loses its model, tools and prompt settings.
            _, runner_id, runner_config = RunnerConfigResolver.resolve_agent_config(config)
        # Never promote a schedule request into a grant. Only explicit Agent selections qualify.
        selected = config.get('allowed_tools') if isinstance(config, dict) else None
        allowed = {name for name in selected if isinstance(name, str)} if isinstance(selected, list) else set()
        choices = (requested_tools or sorted(allowed)) if member else (requested_tools or [])
        names = list(dict.fromkeys(name for name in choices if name in allowed and name.strip()))
        return AgentBinding(
            binding_id=f'schedule_{agent_uuid}',
            max_concurrent_runs=config.get('max_concurrent_runs', 0),
            resource_policy=ResourcePolicy(
                allowed_tool_names=names or None,
                allowed_skill_names=config.get('allowed_skills'),
            ),
            scope=BindingScope(scope_type='agent', scope_id=agent_uuid),
            event_types=['schedule.triggered'],
            runner_id=runner_id,
            runner_config=runner_config,
            agent_id=agent_uuid,
            processor_id=agent_uuid,
            processor_type='agent',
        )

    async def _pin_plugin_tools(
        self, context: ScheduledExecutionContext, binding: AgentBinding, *, scope: str | None = None
    ) -> SchedulePlugin | None:
        policy = binding.resource_policy
        requested = set(policy.allowed_tool_names or ())
        policy.allowed_tool_names = None
        needs_sender = context.action_spec.get('artifact_ids') and context.author[0] == 'plugin'
        if not (requested or scope or needs_sender):
            return None
        try:
            creator = await resolve_schedule_plugin(self.ap, context, scope)
        except PermissionError:
            if scope is not None:
                raise
            # Unmarked legacy tasks can still run without delegated tools.
            return None
        if not requested:
            return creator
        execution = await self.delivery._execution_context(context.workspace_uuid, '')
        catalog = await self.ap.tool_mgr.get_resolved_tool_catalog(execution)
        pinned = context.action_spec.get('requested_tool_sources') or {}
        self.pin_assignment_tools(policy, requested, creator, catalog, pinned)
        return creator

    @staticmethod
    def pin_assignment_tools(policy, requested, creator, catalog, pinned, *, private_sandbox=False):
        """Intersect Agent selections with approved implementations for one installation."""
        from ..provider.tools.loaders.native import SANDBOX_TOOL_NAMES

        sources = {}
        for item in catalog:
            name = item.get('name')
            if name not in requested:
                continue
            if name in pinned:
                # A queued request cannot switch owners or fall back to a creator callback.
                if (
                    name not in SANDBOX_TOOL_NAMES
                    and creator.sandbox_scope
                    and creator.delegated_tools.get(name) == pinned[name]
                    and item.get('source') == 'plugin'
                    and item.get('source_id') == pinned[name]
                ):
                    sources[name] = {'source': 'plugin', 'source_id': pinned[name]}
            elif (creator.sandbox_scope or private_sandbox) and name in SANDBOX_TOOL_NAMES:
                # A plugin callback with the same name cannot substitute for a native tool.
                if item.get('source') == 'builtin' and not item.get('source_id'):
                    sources[name] = {'source': 'builtin', 'source_id': None}
            elif item.get('source') == 'plugin' and item.get('source_id') == creator.owner:
                sources[name] = {'source': 'plugin', 'source_id': creator.owner}
        policy.allowed_tool_names = list(sources) or None
        policy.allowed_tool_sources = sources or None

    @staticmethod
    def _event(context: ScheduledExecutionContext, spec: AgentActionSpec) -> AgentEventEnvelope:
        """A ``schedule.triggered`` event in the task's own conversation; never a user message."""
        return build_schedule_event(
            workspace_uuid=context.workspace_uuid,
            task_uuid=context.task_uuid,
            run_uuid=context.run_uuid,
            task_name=context.task_name,
            trigger_source=context.trigger_source,
            scheduled_for=context.scheduled_for,
            timezone_name=context.timezone,
            instruction=spec.prompt_template,
            instruction_author='member' if context.is_member_agent_task else 'agent',
            allow_skip=False,
            origin_schedule_task_uuid=context.origin_schedule_task_uuid,
            trigger_depth=context.trigger_depth,
            extra={
                'artifact_ids': list(spec.artifact_ids),
                'task_mode': 'internal' if context.author[0] == 'plugin' else 'isolated',
            },
        )

    async def _input_grant(self, execution, context, event, plugin):
        ids = context.action_spec.get('artifact_ids')
        if not ids:
            return None
        if not context.task_uuid:
            raise InputBindingDenied('Missing task identity')
        kind, identity = context.author
        if plugin and (kind, identity) == ('plugin', plugin.installation_uuid):
            operations = {'workspace_operations': plugin.workspace_operations, 'capabilities': ()}
            owner = installation_request(self.ap, execution, identity, operations)
        elif kind in ('member', 'api_key'):
            with input_binding():
                owner = await self.ap.artifact_service.resolve_owner(
                    execution, 'account' if kind == 'member' else kind, identity
                )
        else:
            raise InputBindingDenied('Unknown task authority')
        return await InputGrant.for_task(
            self.ap.artifact_service,
            execution,
            owner,
            ids,
            event.input,
            hold=InputHold.task(context.task_uuid),
            required=frozenset({'schedule.create'}),
        )

    async def _invoke(
        self,
        event: AgentEventEnvelope,
        binding: AgentBinding,
        context: ScheduledExecutionContext,
        run: ScheduledRunObserver,
        sandbox_scope: str | None,
        creator: SchedulePlugin | None,
    ) -> Any:
        callable_runner = self.runner
        if callable_runner is not None:
            if context.action_spec.get('artifact_ids'):
                raise InputBindingDenied('Task files require an authorized execution')
            result = callable_runner(event, binding, context)
        else:
            if self.orchestrator is None or not callable(getattr(self.orchestrator, 'run', None)):
                raise RuntimeError('agent orchestrator is unavailable')
            execution_context = await self.delivery._execution_context(context.workspace_uuid, '')
            if not hasattr(execution_context, 'workspace_uuid'):
                raise RuntimeError('Workspace execution binding is unavailable')
            grant = await self._input_grant(execution_context, context, event, creator)
            result = self.orchestrator.run(
                event,
                binding,
                adapter_context={
                    '_execution_context': execution_context,
                    '_input_grant': grant,
                    '_link_run': partial(self.bind_agent_run, context) if self.bind_agent_run else None,
                    '_on_run_created': run.on_created,
                    '_result_observer': run.observe,
                    # Transport this out of band. No event payload or prompt can
                    # opt a Runner into the native member-schedule tool path.
                    '_isolated_schedule': context,
                    '_sandbox_scope': sandbox_scope,
                    '_schedule_plugin': creator,
                },
            )
        if inspect.isawaitable(result):
            return await result
        if hasattr(result, '__aiter__'):
            return await run.collect(result)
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

        delivery = spec.response_delivery
        if delivery.mode == 'bot_target' and delivery.condition != 'on_failure' and self.runner is None:
            # Legacy tasks that answer into a bot conversation now run as a
            # ``conversation`` task with a fixed Agent: the event enters that
            # conversation, and the bot's policy, transcript and monitoring apply.
            executor = self.conversation_executor
            if executor is None:
                from ..platform.schedule_conversation import ConversationScheduledExecutor

                executor = self.conversation_executor = ConversationScheduledExecutor(
                    self.ap, delivery_service=self.delivery
                )
            if not delivery.target or not delivery.bot_uuid:
                return ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID, reason='invalid_action_spec')
            if await self._agent(context.workspace_uuid, spec.agent_uuid) is None:
                return ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID, reason='agent_not_found')
            return await executor.run(
                context,
                bot_uuid=delivery.bot_uuid,
                target_type=delivery.target.target_type,
                target_id=delivery.target.target_id,
                agent_uuid=spec.agent_uuid,
                instruction=spec.prompt_template,
                allow_skip=delivery.condition == 'on_non_empty',
            )

        run = ScheduledRunObserver()

        result: Any = None
        try:
            agent = await self._agent(context.workspace_uuid, spec.agent_uuid)
            if agent is None:
                await self._deliver_failure(context, spec, result)
                return ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID, reason='agent_not_found')
            member = context.is_member_agent_task
            binding = self._binding(agent, spec.agent_uuid, spec.requested_tools, member=member)
            creator = None
            sandbox_scope = None
            try:
                if spec.sandbox_group:
                    if not member or self.member_sandbox is None:
                        raise PermissionError('Member sandbox unavailable')
                    sandbox_scope = await self.member_sandbox(context, spec.sandbox_group)
                elif not member or spec.sandbox_scope is not None:
                    creator = await self._pin_plugin_tools(context, binding, scope=spec.sandbox_scope)
                    sandbox_scope = creator.sandbox_scope if creator else None
            except PermissionError:
                return ScheduledExecutionResult.failure(ErrorBucket.PERMISSION_DENIED, reason='sandbox_scope_denied')
            result = await self._invoke(self._event(context, spec), binding, context, run, sandbox_scope, creator)
            if run.cancelled:
                return ScheduledExecutionResult(
                    status='cancelled', status_reason='runner_cancelled', agent_run_id=run.run_id
                )
            text = self._text(result).strip()
            if run.run_id is None:
                run.run_id = _value(result, 'agent_run_id') or _value(result, 'run_id') or _value(result, 'id')
            delivery = spec.response_delivery
            should_deliver = delivery.mode == 'bot_target' and delivery.target is not None
            if delivery.condition == 'on_non_empty':
                should_deliver = should_deliver and not is_skip(text)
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
                        exc.bucket, reason=str(exc), result_summary=text, agent_run_id=run.run_id
                    )
            return ScheduledExecutionResult.success(
                # Run summaries are workspace-visible. A file task publishes only explicit artifacts.
                spec.history_text(text),
                agent_run_id=run.run_id,
                monitoring_message_id=message_id,
            )
        except InputBindingDenied:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMISSION_DENIED, reason='task_files_unavailable', agent_run_id=run.run_id
            )
        except Exception as exc:
            await self._deliver_failure(context, spec, result)
            # A private file run may already have published an asset. Preserve ordinary Agent retry policy.
            uncertain = spec.artifact_ids and run.run_id
            return ScheduledExecutionResult.failure(
                ErrorBucket.DELIVERY_UNKNOWN if uncertain else ErrorBucket.TEMPORARY_UNAVAILABLE,
                reason='agent_execution_failed',
                error_message=spec.history_text(str(exc)),
                agent_run_id=run.run_id,
            )


__all__ = ['AgentScheduledExecutor']
