"""Transaction-bound message counts and replaceable ingress credits."""

import datetime
import json

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..entity.persistence.monitoring import MonitoringSession, MonitoringSessionReceipt
from .dialect import resolve_dialect_name, upsert_insert_factory
from .write_admission import timed_summary
from .datetime_utils import as_naive_utc
from .session_summary_contract import (
    SessionSummaryChange,
    message_source_key,
    monitoring_session_id_from_conversation,
)


SESSION_KEY = ['workspace_uuid', 'bot_id', 'session_id']
RECEIPT_KEY = ['workspace_uuid', 'bot_id', 'source_key']


def message_summary_change(workspace: str, row) -> SessionSummaryChange:
    """Use the same stored message facts for live writes and historical repair."""
    return SessionSummaryChange(
        workspace=workspace,
        bot_id=row['bot_id'],
        session_id=row['session_id'] or '',
        source_key=message_source_key(row['id']),
        event_id=row['event_id'],
        timestamp=row['timestamp'],
        bot_name=row['bot_name'] or '',
        pipeline_id=row['pipeline_id'] or '',
        pipeline_name=row['pipeline_name'] or '',
        platform=row['platform'],
        user_id=row['user_id'],
        user_name=row['user_name'],
        role=row['role'] or 'user',
    )


def ingress_summary_change(workspace: str, row) -> SessionSummaryChange:
    """Project persisted ingress identities and the first route with a target."""
    metadata = json.loads(row['metadata_json'] or '{}')
    if not isinstance(metadata, dict):
        raise ValueError('Ingress metadata must be a JSON object')
    route = next(
        (route for route in metadata.get('routes') or () if isinstance(route, dict) and route.get('target_uuid')),
        {},
    )
    return SessionSummaryChange(
        workspace=workspace,
        bot_id=row['bot_id'],
        session_id=monitoring_session_id_from_conversation(row['conversation_id'], row['actor_id']),
        source_key=f'event:{row["event_id"]}',
        timestamp=row['event_time'] or row['created_at'],
        bot_name=metadata.get('bot_name') or '',
        pipeline_id=route.get('target_uuid') or '',
        pipeline_name=route.get('target_type') or '',
        platform=metadata.get('platform'),
        user_id=row['actor_id'],
        user_name=row['actor_name'],
    )


SNAPSHOT_FIELDS = ('bot_name', 'platform', 'user_id', 'user_name', 'pipeline_id', 'pipeline_name')


def _snapshot(change):
    return {
        'source_key': change.source_key,
        'timestamp': as_naive_utc(change.timestamp).isoformat(),
        'role': change.role,
        **{field: getattr(change, field) for field in SNAPSHOT_FIELDS},
    }


def _rank(snapshot):
    if snapshot['source_key'] is None:
        return (-1, '', b'')
    return (int(snapshot['role'] != 'assistant'), snapshot['timestamp'], snapshot['source_key'].encode('utf-8'))


class SessionSummaryWriter:
    def __init__(self, dialect: object):
        dialect_name = resolve_dialect_name(dialect)
        self._insert = upsert_insert_factory(dialect_name)
        self._collation = 'C' if dialect_name == 'postgresql' else 'BINARY'

    @staticmethod
    def _scope(model, workspace, bot_id=None, identity=None):
        conditions = [model.workspace_uuid == workspace]
        if bot_id is not None:
            conditions.append(model.bot_id == bot_id)
        if identity is not None:
            conditions.append(model.session_id == identity)
        return conditions

    async def _lock_events(self, session, workspace, bot_id, event_ids, timestamp, *, covered=False):
        """Lock a message's aliases in stable order, even for events that have not arrived yet."""
        receipt = MonitoringSessionReceipt
        rows = [
            dict(
                workspace_uuid=workspace,
                bot_id=bot_id,
                source_key=f'event:{key}',
                event_id=key,
                role='event',
                covered=covered,
                timestamp=timestamp,
            )
            for key in sorted(event_ids)
        ]
        insert = self._insert(receipt.__table__)
        latest = insert.excluded.timestamp
        result = await session.execute(
            insert.on_conflict_do_update(
                index_elements=RECEIPT_KEY,
                set_={'timestamp': sa.case((receipt.timestamp < latest, latest), else_=receipt.timestamp)},
            ).returning(receipt.source_key, receipt.session_id, receipt.covered),
            rows,
        )
        return result.mappings().all()

    async def _cover_events(self, session, workspace, bot_id, states):
        keys = [row['source_key'] for row in states if not row['covered']]
        if keys:
            receipt = MonitoringSessionReceipt
            await session.execute(
                sa.update(receipt)
                .where(*self._scope(receipt, workspace, bot_id), receipt.source_key.in_(keys))
                .values(covered=True, session_id=None, candidate_snapshot=None, source_timestamp=None)
            )

    async def _lock_summaries(self, session, workspace, identities, change=None):
        """Lock sorted (bot, session) keys before message receipt FK checks."""
        model = MonitoringSession
        rows = {}
        for bot_id, identity in sorted(identities):
            key = self._scope(model, workspace, bot_id, identity)
            if change is not None and (bot_id, identity) == (change.bot_id, change.session_id):
                timestamp = as_naive_utc(change.timestamp)
                # Updating the key takes FOR UPDATE, and recreates a deleted row.
                insert = self._insert(model.__table__)
                statement = insert.on_conflict_do_update(
                    index_elements=SESSION_KEY, set_={'session_id': insert.excluded.session_id}
                ).returning(*model.__table__.c)
                params = dict(
                    workspace_uuid=workspace,
                    bot_id=bot_id,
                    session_id=identity,
                    bot_name='',
                    pipeline_id='',
                    pipeline_name='',
                    message_count=0,
                    source_count=0,
                    start_time=timestamp,
                    last_activity=timestamp,
                    is_active=True,
                )
            else:
                statement = sa.select(model.__table__).where(*key).with_for_update()
                params = {}
            locked = (await session.execute(statement, params)).mappings().one_or_none()
            if locked is not None:
                rows[bot_id, identity] = locked
        return rows

    async def _refresh(self, session, row, delta=0, *, backfill=False, observed=None, immutable=None):
        """Persist the sealed base, winning metadata and counters under the same summary lock."""
        model, receipt = MonitoringSession, MonitoringSessionReceipt
        workspace, bot_id, identity = row['workspace_uuid'], row['bot_id'], row['session_id']
        key = self._scope(model, workspace, bot_id, identity)
        count = row['source_count'] + delta
        displayed = max(row['message_count'], count) if backfill else row['message_count'] + delta
        if count < 0 or displayed < 0:
            raise ValueError('Session summary counts cannot be negative')
        if count == 0 and displayed == 0:
            await session.execute(sa.delete(model).where(*key))
            return
        candidate = (
            await session.execute(
                sa.select(receipt.candidate_snapshot)
                .where(
                    *self._scope(receipt, workspace, bot_id, identity),
                    receipt.candidate_snapshot.is_not(None),
                )
                .order_by(receipt.source_timestamp.desc(), receipt.source_key.collate(self._collation).desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        values = dict(source_count=count, message_count=displayed)
        base = json.loads(row['base_snapshot']) if row['base_snapshot'] is not None else None
        # Keep a legacy snapshot only until an immutable source wins. A replaceable
        # ingress must never be copied into the base while its receipt is live.
        if base is None and immutable is None and row['metadata_source_key'] is None and row['message_count'] > 0:
            immutable = {
                'source_key': None,
                'timestamp': None,
                'role': None,
                **{field: row[field] for field in SNAPSHOT_FIELDS},
            }
        if immutable is not None and (base is None or _rank(immutable) >= _rank(base)):
            base = immutable
            values['base_snapshot'] = json.dumps(base)
        snapshots = [base] if base is not None else []
        if candidate is not None:
            snapshots.append(json.loads(candidate))
        if snapshots:
            selected = max(snapshots, key=_rank)
            values.update({field: selected[field] for field in SNAPSHOT_FIELDS})
            values.update(
                metadata_source_key=selected['source_key'],
                metadata_role=selected['role'],
                metadata_timestamp=(
                    datetime.datetime.fromisoformat(selected['timestamp']) if selected['timestamp'] else None
                ),
            )
        if observed is not None:
            values.update(
                start_time=min(row['start_time'], observed), last_activity=max(row['last_activity'], observed)
            )
        await session.execute(sa.update(model.__table__).where(*key), values)

    @timed_summary
    async def link_event(self, session: AsyncSession, workspace: str, bot_id: str, message_id: str, event_id: str):
        """Keep the message credit and retire an uncovered ingress credit once."""
        timestamp = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        [state] = await self._lock_events(session, workspace, bot_id, [event_id], timestamp)
        receipt = MonitoringSessionReceipt
        predicates = [*self._scope(receipt, workspace, bot_id), receipt.source_key == f'message:{message_id}']
        statement = sa.select(receipt.session_id, receipt.event_id, receipt.role).where(*predicates)
        message = (await session.execute(statement)).mappings().one_or_none()
        if message is None or message['role'] == 'assistant':
            return
        identities = {(bot_id, message['session_id'])}
        owner = state['session_id']
        if owner is not None:
            identities.add((bot_id, owner))
        # The same lock order as apply_once also serializes a message replay.
        locked = await self._lock_summaries(session, workspace, identities)
        message = (await session.execute(statement.with_for_update())).mappings().one_or_none()
        if message is None:
            return
        if message['event_id'] is not None:
            if message['event_id'] != event_id:
                raise ValueError('A message cannot be linked to two events')
            return
        await self._cover_events(session, workspace, bot_id, [state])
        await session.execute(sa.update(receipt).where(*predicates).values(event_id=event_id, timestamp=timestamp))
        if owner is not None:
            await self._refresh(session, locked[bot_id, owner], -1)

    @timed_summary
    async def apply_once(self, session: AsyncSession, change: SessionSummaryChange, *, backfill: bool = False) -> bool:
        """Project a source in its transaction; distinct message rows always count."""
        if not change.session_id:
            return False
        receipt = MonitoringSessionReceipt
        workspace, bot_id, identity = change.workspace, change.bot_id, change.session_id
        timestamp = as_naive_utc(change.timestamp)
        deltas = {}
        immutable = None
        ingress = change.source_key.startswith('event:')
        if ingress:
            [state] = await self._lock_events(
                session, workspace, bot_id, [change.source_key.removeprefix('event:')], timestamp
            )
            if state['covered']:
                return False
            previous_owner = state['session_id']
            if previous_owner is not None and previous_owner != identity:
                if (
                    previous_owner.startswith('group_')
                    and '#' not in previous_owner
                    and change.user_id not in (None, '')
                    and identity == monitoring_session_id_from_conversation(previous_owner, change.user_id)
                ):
                    deltas[previous_owner] = deltas.get(previous_owner, 0) - 1
                    claimed = True
                else:
                    raise ValueError('An ingress event cannot belong to two conversations')
            else:
                claimed = previous_owner is None
        elif change.role != 'assistant':
            # Legacy message.id matching is part of the historical detail contract.
            aliases = {change.source_key.removeprefix('message:'), change.event_id} - {None}
            states = await self._lock_events(session, workspace, bot_id, aliases, timestamp, covered=True)
            await self._cover_events(session, workspace, bot_id, states)
            for state in states:
                owner = state['session_id']
                if owner is not None:
                    deltas[owner] = deltas.get(owner, 0) - 1
        locked_rows = await self._lock_summaries(
            session, workspace, {(bot_id, key) for key in deltas} | {(bot_id, identity)}, change
        )
        if ingress:
            await session.execute(
                sa.update(receipt)
                .where(*self._scope(receipt, workspace, bot_id), receipt.source_key == change.source_key)
                .values(
                    session_id=identity, candidate_snapshot=json.dumps(_snapshot(change)), source_timestamp=timestamp
                )
            )
        else:
            result = await session.execute(
                self._insert(receipt.__table__).on_conflict_do_nothing(index_elements=RECEIPT_KEY),
                dict(
                    workspace_uuid=workspace,
                    bot_id=bot_id,
                    session_id=identity,
                    source_key=change.source_key,
                    event_id=change.event_id,
                    role=change.role,
                    covered=False,
                    timestamp=timestamp,
                ),
            )
            claimed = bool(result.rowcount)
            if claimed:
                immutable = _snapshot(change)
            else:
                previous = (
                    await session.execute(
                        sa.select(receipt.session_id, receipt.role, receipt.event_id).where(
                            *self._scope(receipt, workspace, bot_id), receipt.source_key == change.source_key
                        )
                    )
                ).one()
                if tuple(previous) != (identity, change.role, change.event_id):
                    raise ValueError('A summary message identity cannot change')
        deltas[identity] = deltas.get(identity, 0) + int(claimed)
        for owner, delta in sorted(deltas.items()):
            observed, snapshot = (timestamp, immutable) if owner == identity else (None, None)
            await self._refresh(
                session, locked_rows[bot_id, owner], delta, backfill=backfill, observed=observed, immutable=snapshot
            )
        return claimed

    @timed_summary
    async def expire_ingress(self, session: AsyncSession, workspace: str, cutoff, keys) -> int:
        """Seal expired candidates before deleting their event anchors, in one transaction."""
        if not keys:
            return 0
        receipt = MonitoringSessionReceipt
        rows = (
            (
                await session.execute(
                    sa.select(receipt.__table__)
                    .where(
                        receipt.workspace_uuid == workspace,
                        receipt.source_key.startswith('event:'),
                        receipt.timestamp < cutoff,
                        sa.tuple_(receipt.bot_id, receipt.source_key).in_(keys),
                    )
                    .order_by(receipt.bot_id, receipt.source_key)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .all()
        )
        if not rows:
            return 0
        owners = {}
        for row in rows:
            if row['session_id'] is not None:
                candidates = owners.setdefault((row['bot_id'], row['session_id']), [])
                if row['candidate_snapshot'] is not None:
                    candidates.append(json.loads(row['candidate_snapshot']))
        locked = await self._lock_summaries(session, workspace, owners)
        # Only remove the rows actually locked above; another writer may own a skipped key.
        await session.execute(
            sa.delete(receipt).where(
                receipt.workspace_uuid == workspace,
                sa.tuple_(receipt.bot_id, receipt.source_key).in_([(r['bot_id'], r['source_key']) for r in rows]),
            )
        )
        for key in sorted(owners):
            await self._refresh(session, locked[key], immutable=max(owners[key], key=_rank, default=None))
        return len(rows)
