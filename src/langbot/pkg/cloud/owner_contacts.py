"""Who to email about a Cloud Workspace, and in which language.

An owner's language is their LangBot Account preference, which lives in Space.
"""

from __future__ import annotations

import re
import typing

import sqlalchemy as sa

from ..entity.persistence.user import AccountStatus, User
from ..entity.persistence.workspace import MembershipStatus, WorkspaceMembership
from ..i18n import normalize_language
from ..i18n.workspace import get_workspace_language

_EMAIL_RE = re.compile(r'^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{1,63}$')


class OwnerLanguageProvider(typing.Protocol):
    async def fetch_owner_languages(self, instance_uuid: str, workspace_uuid: str) -> dict[str, str]:
        """Preferred language of each active Workspace owner, keyed by account UUID."""
        ...


async def owner_recipients(ap, workspace_uuid: str, *, require_language: bool) -> list[tuple[str, str]]:
    """Return ``(email, language)`` for every active owner.

    When Space cannot be reached, ``require_language`` raises so the caller can
    retry later; otherwise the Workspace language is used.
    """

    statement = (
        sa.select(User.uuid, User.normalized_email)
        .join(WorkspaceMembership, User.uuid == WorkspaceMembership.account_uuid)
        .where(
            WorkspaceMembership.workspace_uuid == workspace_uuid,
            WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
            WorkspaceMembership.role == 'owner',
            User.status == AccountStatus.ACTIVE.value,
        )
        .order_by(WorkspaceMembership.created_at)
    )
    async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
        rows = (await uow.execute(statement)).all()
    owners = {email: account for account, email in rows if email and _EMAIL_RE.match(email)}
    if not owners:
        return []

    preferred: dict[str, str] = {}
    provider = getattr(ap, 'cloud_owner_languages', None)
    if provider is not None:
        try:
            preferred = await provider.fetch_owner_languages(ap.deployment.instance_uuid, workspace_uuid)
        except Exception:
            if require_language:
                raise
    fallback = await get_workspace_language(ap, workspace_uuid)
    return [
        (email, normalize_language(preferred[account]) if preferred.get(account) else fallback)
        for email, account in owners.items()
    ]


async def workspace_name(ap, workspace_uuid: str) -> str:
    try:
        workspace = await ap.workspace_service.get_workspace(workspace_uuid)
        return str(getattr(workspace, 'name', '') or 'Workspace')
    except Exception:
        return 'Workspace'


def workspace_url(ap, workspace_uuid: str, path: str) -> str | None:
    """Public WebUI link that opens ``path`` in this Workspace."""

    try:
        from ..workspace.invitation_delivery import InvitationDeliveryService

        base = InvitationDeliveryService(ap)._public_web_url().rstrip('/')
    except Exception:
        return None
    if not base or base.startswith('http://127.0.0.1') or base.startswith('http://localhost'):
        return None
    return f'{base}{path}?workspace={workspace_uuid}'
