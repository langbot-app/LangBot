"""Resolve a direct plugin assignment for admission and again when its Run is claimed."""

from __future__ import annotations

from ..api.application.plugin_permissions import load_schedule_installation
from ..api.context import ExecutionContext, PrincipalType
from ..schedule.schemas import AgentActionSpec
from ..schedule.spi import SchedulePlugin, ScheduledExecutionContext
from .runner.host_models import AgentBinding, AgentEventEnvelope, DeliveryPolicy, StatePolicy
from .schedule_executor import AgentScheduledExecutor, assignment_plugin


class DelegationSpec(AgentActionSpec):
    """Allow an output-only producer to opt into file isolation before any input exists."""

    private_files: bool = False


async def resolve_delegation(
    ap, execution: ExecutionContext, installation_uuid: str, action_spec: dict, run_id: str
) -> tuple[AgentBinding, AgentEventEnvelope, dict]:
    """Only an installed plugin may select a saved Agent for an isolated, targetless assignment."""
    spec = DelegationSpec.model_validate(action_spec, strict=True)
    if spec.artifact_ids:
        spec.private_files = True
    if (
        spec.sandbox_group
        or (spec.private_files and spec.sandbox_scope)
        or spec.conversation_mode != 'isolated'
        or spec.response_delivery.mode != 'none'
        or not spec.prompt_template.strip()
    ):
        raise ValueError('Invalid delegation action')
    workspace = execution.workspace_uuid
    actor = execution.trigger_principal
    if not installation_uuid or (
        actor is not None
        and (actor.principal_type != PrincipalType.PLUGIN or actor.installation_uuid != installation_uuid)
    ):
        raise PermissionError('Invalid delegation principal')
    setting, grants = await load_schedule_installation(ap, workspace, installation_uuid)
    required = {'agent.list', 'agent.delegation.submit', 'agent.delegation.receipt'}
    if not setting.enabled or setting.tombstoned_at or not required.issubset(grants['workspace_operations']):
        raise PermissionError('Agent delegation unavailable')
    creator = assignment_plugin(workspace, installation_uuid, spec.sandbox_scope, setting, grants)
    agent = await ap.agent_service.get_agent(execution, spec.agent_uuid)
    if not agent or agent['kind'] != 'agent':
        raise ValueError('Agent unavailable')
    binding = AgentScheduledExecutor._binding(agent, spec.agent_uuid, spec.requested_tools)
    binding.binding_id = f'delegation:{spec.agent_uuid}'
    binding.state_policy = StatePolicy(enable_state=False, state_scopes=[])
    binding.delivery_policy = DeliveryPolicy(enable_streaming=False, enable_reply=False, enable_interactions=False)
    policy = binding.resource_policy
    policy.allow_plugin_storage = False
    policy.allowed_skill_names = policy.allowed_skill_names or []
    if policy.allowed_tool_names:
        catalog = await ap.tool_mgr.get_resolved_tool_catalog(execution)
        AgentScheduledExecutor.pin_assignment_tools(
            policy,
            policy.allowed_tool_names,
            creator,
            catalog,
            spec.requested_tool_sources,
            private_sandbox=spec.private_files and 'schedule.sandbox' in grants['capabilities'],
        )
        # Catalog discovery order may differ on the Host that claims the Run.
        if policy.allowed_tool_names:
            policy.allowed_tool_names.sort()

    # Preserve the existing internal assignment turn and callback identities. The
    # handoff Run owns these IDs directly, without a schedule or scheduler history.
    task = ScheduledExecutionContext(
        workspace_uuid=workspace,
        task_uuid=run_id,
        run_uuid=run_id,
        occurrence_key=run_id,
        trigger_source='delegation',
        scheduled_for=None,
        action_type='agent',
        agent_creator=f'schedule:plugin:{installation_uuid}',
        action_spec=spec.model_dump(mode='json'),
    )
    event = AgentScheduledExecutor._event(task, spec)
    return (
        binding,
        event,
        {
            '_isolated_schedule': task,
            '_schedule_plugin': creator,
            '_sandbox_scope': creator.sandbox_scope,
        },
    )


def reusable_delegation_scope(adapter, execution, run_id, event, grant) -> bool:
    """A private trace may reuse a directory only for an authorized, file-free assignment."""
    creator = adapter.get('_schedule_plugin')
    task = adapter.get('_isolated_schedule')
    actor = execution.trigger_principal
    return bool(
        isinstance(creator, SchedulePlugin)
        and creator.sandbox_scope
        and creator.sandbox_scope == adapter.get('_sandbox_scope')
        and actor
        and actor.principal_type == PrincipalType.PLUGIN
        and actor.installation_uuid == creator.installation_uuid
        and isinstance(task, ScheduledExecutionContext)
        and task.trigger_source == 'delegation'
        and task.run_uuid == run_id
        and task.workspace_uuid == execution.workspace_uuid
        and not task.action_spec.get('artifact_ids')
        and not task.action_spec.get('private_files')
        and not (grant and grant.ids)
        and not event.input.attachments
    )
