"""Shared tenant and placement checks for physical keys and immutable content."""

from __future__ import annotations

from sqlalchemy.exc import SQLAlchemyError

from ..api.authz import WorkspaceRequiredError
from ..api.context import ExecutionContext, RequestContext


def execution_scope(
    context: ExecutionContext | RequestContext,
) -> tuple[str, str, int]:
    if not isinstance(context, (ExecutionContext, RequestContext)):
        raise WorkspaceRequiredError('Storage operations require an explicit Workspace context')
    instance_uuid = context.instance_uuid.strip()
    workspace_uuid = context.workspace_uuid.strip()
    generation = context.placement_generation
    if not instance_uuid or not workspace_uuid:
        raise WorkspaceRequiredError('Storage operations require an instance and Workspace')
    if generation <= 0:
        raise WorkspaceRequiredError('Storage operations require a positive placement generation')
    return instance_uuid, workspace_uuid, generation


def _check_binding(scope, binding):
    current = (binding.instance_uuid, binding.workspace_uuid, binding.placement_generation)
    if current != scope:
        raise WorkspaceRequiredError('Storage execution scope is unavailable')


async def require_active_scope(ap, context: ExecutionContext | RequestContext) -> None:
    """Revalidate the captured generation before touching object storage."""
    scope = execution_scope(context)
    _, workspace, generation = scope
    try:
        binding = await ap.workspace_service.get_execution_binding(workspace, expected_generation=generation)
        _check_binding(scope, binding)
    except Exception as exc:
        raise WorkspaceRequiredError('Storage execution scope is unavailable') from exc


async def read_scoped_metadata(ap, context: ExecutionContext | RequestContext, statement):
    """Use the same fresh snapshot for the placement fence and cached asset authorization."""
    scope = execution_scope(context)
    _, workspace, generation = scope
    try:
        binding, rows = await ap.workspace_service.read_execution_metadata(
            workspace, expected_generation=generation, statement=statement
        )
        _check_binding(scope, binding)
    except SQLAlchemyError:
        raise  # Keep database failures distinguishable from a rejected grant.
    except Exception as exc:
        raise WorkspaceRequiredError('Storage execution scope is unavailable') from exc
    return rows
