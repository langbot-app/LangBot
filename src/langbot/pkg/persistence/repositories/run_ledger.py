"""Run event writes within the caller's existing, parent-locked transaction."""

from __future__ import annotations

import datetime
import json

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ...entity.persistence.agent_run import AgentRun, AgentRunEvent
from .. import resource_urls
from ..dialect import upsert_insert


async def insert_event_once(
    session: AsyncSession,
    *,
    run_id: str,
    sequence: int,
    event_type: str,
    data: dict,
    usage: dict | None,
    source: str,
    metadata: dict | None,
    created_at: datetime.datetime,
) -> tuple[AgentRunEvent, bool]:
    """Return the first event for this sequence and whether this call inserted it."""
    events = AgentRunEvent.__table__

    async def existing():
        return await session.scalar(
            sa.select(AgentRunEvent).where(AgentRunEvent.run_id == run_id, AgentRunEvent.sequence == sequence)
        )

    # Typed URL binds can write to the catalog before the database checks for a conflict.
    if any(resource_urls.fields(data)) or any(resource_urls.fields(metadata)):
        previous = await existing()
        if previous is not None:
            return previous, False

    values = dict(
        run_id=run_id,
        sequence=sequence,
        type=event_type,
        data_json=json.dumps(data),
        usage_json=json.dumps(usage) if usage is not None else None,
        metadata_json=json.dumps(metadata) if metadata is not None else None,
        source=source,
        created_at=created_at,
    )
    statement = (
        upsert_insert(session.get_bind(), events)
        .on_conflict_do_nothing(index_elements=[events.c.run_id, events.c.sequence])
        .returning(events.c.id)
    )
    event_id = await session.scalar(statement, values)
    if event_id is not None:
        return AgentRunEvent(id=event_id, **values), True
    previous = await existing()
    if previous is None:
        raise RuntimeError('Conflicting run event could not be read')
    return previous, False


async def update_deadline(session: AsyncSession, run_id: str, deadline: datetime.datetime | None) -> None:
    """Leave updated_at unchanged if this event did not move the deadline."""
    runs = AgentRun.__table__
    await session.execute(
        runs.update()
        .where(runs.c.run_id == run_id, runs.c.deadline_at.is_distinct_from(deadline))
        .values(deadline_at=deadline)
    )
