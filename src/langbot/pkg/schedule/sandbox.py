"""Resolve current plugin authority for isolated schedules from the stored creator."""

from __future__ import annotations

import hashlib

from ..api.application.contracts import ApplicationAPIException
from ..api.application.plugin_permissions import effective_grants, load_installation
from .spi import ScheduledExecutionContext


async def resolve_schedule_plugin(ap, context: ScheduledExecutionContext, scope: str | None) -> tuple[str, str | None]:
    """Return the callback owner and optional host-only Box identity from one grant snapshot."""
    creator = context.agent_creator or ''
    installation = creator.removeprefix('schedule:plugin:')
    if not installation or creator == installation or not context.workspace_uuid:
        raise PermissionError('A plugin schedule requires a trusted installation')
    try:
        setting = await load_installation(ap, context.workspace_uuid, installation)
    except ApplicationAPIException as exc:
        raise PermissionError('Schedule installation unavailable') from exc
    grants = effective_grants(ap, setting)
    if not setting.enabled or setting.tombstoned_at or 'schedule.create' not in grants['workspace_operations']:
        raise PermissionError('Schedule permission unavailable')
    owner = f'{setting.plugin_author}/{setting.plugin_name}'
    if scope is None:
        return owner, None
    if 'schedule.sandbox' not in grants['capabilities']:
        raise PermissionError('Scheduled sandbox permission unavailable')
    # The label is local to one installation. Never accept a Box ID from the caller.
    identity = f'{context.workspace_uuid}\0{installation}\0{scope}'
    return owner, 'scheduled-' + hashlib.sha256(identity.encode()).hexdigest()
