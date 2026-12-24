"""One-time regional defaults for newly activated Cloud Workspaces."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..i18n.workspace import (
    TIMEZONE_KEY,
    get_workspace_timezone_setting,
    initialize_workspace_locale,
    normalize_timezone,
)
from ..persistence.workspace_metadata import (
    delete_workspace_metadata,
    get_workspace_metadata,
    insert_workspace_metadata_if_absent,
)
from .directory import DirectoryWorkspace

if TYPE_CHECKING:
    from ..workspace.collaboration import ResolvedWorkspaceAccess

# Only new Workspaces await a browser time zone from their initial owner.
_PENDING_TIMEZONE_OWNER = 'initial_timezone_owner'


def _initial_owner(workspace: DirectoryWorkspace) -> str | None:
    # uq_workspace_memberships_one_active_owner enforces a single active owner.
    for member in workspace.members:
        if member.role == 'owner' and member.membership_status == 'active' and member.account_status == 'active':
            return member.account_uuid
    return None


async def initialize_cloud_workspaces(ap, instance_uuid: str, activated: list[DirectoryWorkspace]) -> None:
    """Run after the directory commit, before the first login can finish."""
    owners = []
    for workspace in activated:
        owner = _initial_owner(workspace)
        if not owner:
            continue
        owners.append((workspace.uuid, owner))
        try:
            async with ap.persistence_mgr.tenant_uow(workspace.uuid) as uow:
                await insert_workspace_metadata_if_absent(uow, workspace.uuid, _PENDING_TIMEZONE_OWNER, owner)
        except Exception:
            ap.logger.exception('Could not prepare Workspace time zone for %s', workspace.uuid)

    if owners and ap.cloud_owner_languages is not None:
        ap.task_mgr.create_task(_initialize_languages(ap, instance_uuid, owners), name='cloud-workspace-languages')


async def _initialize_languages(ap, instance_uuid: str, owners: list[tuple[str, str]]) -> None:
    # Keep network requests outside the projection lock and tenant transactions.
    for workspace_uuid, owner in owners:
        try:
            languages = await ap.cloud_owner_languages.fetch_owner_languages(instance_uuid, workspace_uuid)
            if locale := languages.get(owner):
                await initialize_workspace_locale(ap, workspace_uuid, locale)
        except Exception:
            ap.logger.exception('Could not initialize Workspace language for %s', workspace_uuid)


async def initialize_owner_timezone(ap, access: ResolvedWorkspaceAccess, value: str | None) -> None:
    zone = normalize_timezone(value)
    if not zone or access.membership.role != 'owner':
        return
    workspace_uuid = access.workspace.uuid
    try:
        async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            owner = await get_workspace_metadata(uow, workspace_uuid, _PENDING_TIMEZONE_OWNER)
            if not owner or owner != access.membership.account_uuid:
                return
            await insert_workspace_metadata_if_absent(uow, workspace_uuid, TIMEZONE_KEY, zone)
            await delete_workspace_metadata(uow, workspace_uuid, [_PENDING_TIMEZONE_OWNER])
        await get_workspace_timezone_setting(ap, workspace_uuid, refresh=True)
    except Exception:
        ap.logger.exception('Could not initialize Workspace time zone for %s', workspace_uuid)
