import datetime

import sqlalchemy as sa

from ..entity.persistence.metadata import WorkspaceMetadata as Metadata
from .dialect import upsert_insert

ACTIVITY = 'plugins.idle.last_inbound_at'
RESTORED = 'plugins.idle.last_restored_at'
NOTICE = 'plugins.idle.notice_at'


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
