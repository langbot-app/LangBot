"""One policy for choosing a machine and for starting a saved EBA binding."""

from __future__ import annotations

import sqlalchemy as sa

from ...api.authz import Permission, PermissionDeniedError
from ...api.context import ExecutionContext, RequestContext, PrincipalType
from ...entity.persistence.agent import Agent
from ...entity.persistence.execution_runtime import ExecutionRuntime
from ...entity.persistence.pipeline import LegacyPipeline
from .config_resolver import RunnerConfigResolver


def account(context):
    if isinstance(context, RequestContext) and context.principal.principal_type == PrincipalType.ACCOUNT:
        return context.account_uuid
    return None


def can_select(context, runtime):
    return runtime.shared or bool(runtime.owner_uuid and runtime.owner_uuid == account(context))


def runtime_node(runner_id):
    if isinstance(runner_id, str) and runner_id.startswith('runtime:'):
        return runner_id[8:].split('/', 1)[0]
    return None


async def require_runtime_access(ap, context, runner_id):
    """Validate saved selectors too, including direct JSON edits, copies and debug runs."""
    node = runtime_node(runner_id)
    if not node:
        return
    workspace = context if isinstance(context, str) else context.workspace_uuid
    async with ap.persistence_mgr.tenant_uow(workspace) as uow:
        machine = await uow.session.scalar(
            sa.select(ExecutionRuntime).where(
                ExecutionRuntime.workspace_uuid == workspace, ExecutionRuntime.runtime_id == node
            )
        )
        if machine and not can_select(context, machine):
            raise PermissionDeniedError(Permission.RUNTIME_OPERATE.value)


async def authorize_binding(ap, execution, session, runner_id):
    """Personal machines accept EBA work only for explicitly saved Agent/Chat bindings."""
    auth = session['authorization']
    workspace = execution.workspace_uuid
    async with ap.persistence_mgr.tenant_uow(workspace) as uow:
        machine = await uow.session.scalar(
            sa.select(ExecutionRuntime).where(
                ExecutionRuntime.workspace_uuid == workspace, ExecutionRuntime.runtime_id == runtime_node(runner_id)
            )
        )
        if machine is None:
            return False
        if machine.shared:
            return True
        principal = execution.trigger_principal if isinstance(execution, ExecutionContext) else None
        if principal and principal.principal_type in (
            PrincipalType.ACCOUNT,
            PrincipalType.API_KEY,
            PrincipalType.SUPPORT_ADMIN,
        ):
            if (
                principal.principal_type != PrincipalType.ACCOUNT
                or not principal.account_uuid
                or principal.account_uuid != machine.owner_uuid
            ):
                return False
        if auth.get('processor_type') == 'pipeline':
            model, resolve = LegacyPipeline, RunnerConfigResolver.resolve_runner_id
        elif auth.get('processor_type') == 'agent':
            model, resolve = Agent, RunnerConfigResolver.resolve_agent_id
        else:
            return False
        config = await uow.session.scalar(
            sa.select(model.config).where(model.workspace_uuid == workspace, model.uuid == auth.get('processor_id'))
        )
        return isinstance(config, dict) and resolve(config) == runner_id
