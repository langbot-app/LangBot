import datetime

import sqlalchemy as sa

from ..entity.persistence.metadata import WorkspaceMetadata as Metadata
from .dialect import upsert_insert
from .workspace_metadata import get_workspace_metadata, upsert_workspace_metadata

ACTIVITY = 'plugins.idle.last_inbound_at'
RESTORED = 'plugins.idle.last_restored_at'
RESTORING_PREFIX = 'plugins.idle.restoring.'
NOTICE = 'plugins.idle.notice_at'
# '<pending|sent>:<UTC time queued>' for the owner email of the latest idle period.
EMAIL = 'plugins.idle.email'
EMAIL_RETRY_WINDOW = datetime.timedelta(hours=24)


async def touch(uow, scope, now, *, throttle=True):
    value = now.isoformat()
    statement = upsert_insert(uow, Metadata).values(workspace_uuid=scope, key=ACTIVITY, value=value)
    await uow.execute(
        statement.on_conflict_do_update(
            index_elements=['workspace_uuid', 'key'],
            set_={'value': value},
            where=Metadata.value <= (now - datetime.timedelta(hours=1)).isoformat() if throttle else None,
        )
    )


async def active_at(uow, scope, *, lock=False):
    query = sa.select(Metadata.value).where(Metadata.workspace_uuid == scope, Metadata.key == ACTIVITY)
    value = (await uow.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
    return datetime.datetime.fromisoformat(value) if value else None


async def release_restore_guard(uow, scope, key) -> bool:
    """Claim the right to finalize or compensate this specific restore."""
    result = await uow.execute(sa.delete(Metadata).where(Metadata.workspace_uuid == scope, Metadata.key == key))
    return result.rowcount == 1


async def update_restore_guard(uow, scope, key, *, expires):
    """Renew only an existing restore. A sweep may have reclaimed it."""
    result = await uow.execute(
        sa.update(Metadata)
        .where(Metadata.workspace_uuid == scope, Metadata.key == key)
        .values(value=expires.isoformat())
    )
    if result.rowcount != 1:
        raise RuntimeError('Plugin restore guard was lost during startup')


async def sweep_blocked(uow, scope, *, last_active, now, dry_run):
    """Check for a racing restore or new activity after selecting the sweep candidates."""
    rows = await uow.execute(
        sa.select(Metadata.key, Metadata.value).where(
            Metadata.workspace_uuid == scope,
            sa.or_(Metadata.key.in_((ACTIVITY, RESTORED)), Metadata.key.startswith(RESTORING_PREFIX)),
        )
    )
    expired = []
    for key, value in rows:
        if key.startswith(RESTORING_PREFIX):
            if datetime.datetime.fromisoformat(value) > now:
                return True
            expired.append(key)
        elif datetime.datetime.fromisoformat(value) > last_active:
            return True
    if expired and not dry_run:
        # A restore may have renewed or finished between our read and delete.
        # In either case the sweep no longer owns every observed expiry.
        result = await uow.execute(
            sa.delete(Metadata).where(
                Metadata.workspace_uuid == scope, Metadata.key.in_(expired), Metadata.value <= now.isoformat()
            )
        )
        return result.rowcount != len(expired)
    return False


async def queue_email(uow, scope, *, last_active, now):
    """Queue one owner email per idle period, in the sweep's own transaction."""
    current = await get_workspace_metadata(uow, scope, EMAIL)
    if current and datetime.datetime.fromisoformat(current.partition(':')[2]) > last_active:
        return
    await upsert_workspace_metadata(uow, scope, EMAIL, f'pending:{now.isoformat()}')


async def claim_email(uow, scope, *, now) -> str | None:
    """Claim the queued email so that only one Core sends it. Stale ones are dropped."""
    current = await get_workspace_metadata(uow, scope, EMAIL)
    if not current or not current.startswith('pending:'):
        return None
    queued_at = current.removeprefix('pending:')
    if not await _swap_email(uow, scope, current, f'sent:{queued_at}'):
        return None
    if datetime.datetime.fromisoformat(queued_at) < now - EMAIL_RETRY_WINDOW:
        return None
    return queued_at


async def release_email(uow, scope, queued_at) -> None:
    """Return a failed delivery to the queue for the next sweep."""
    await _swap_email(uow, scope, f'sent:{queued_at}', f'pending:{queued_at}')


async def _swap_email(uow, scope, old, new) -> bool:
    result = await uow.execute(
        sa.update(Metadata)
        .where(Metadata.workspace_uuid == scope, Metadata.key == EMAIL, Metadata.value == old)
        .values(value=new)
    )
    return result.rowcount == 1
