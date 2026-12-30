"""Only the summary table is available to the interactive list implementation."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..entity.persistence.monitoring import MonitoringSession
from .session_summary_contract import SessionListFilter, parse_group_member_id


SessionScope = Callable[[str], AbstractAsyncContextManager[AsyncSession]]
SUMMARY_FIELDS = (
    'workspace_uuid',
    'bot_id',
    'session_id',
    'bot_name',
    'pipeline_id',
    'pipeline_name',
    'message_count',
    'start_time',
    'last_activity',
    'is_active',
    'platform',
    'user_id',
    'user_name',
)


class SqlSessionSummaryReader:
    def __init__(self, session_scope: SessionScope):
        self._session_scope = session_scope

    async def list_candidates(
        self, workspace: str, bot_ids: list[str], q: str, types: list[str], limit: int, offset: int
    ) -> tuple[list[dict], int]:
        model = MonitoringSession
        query = (
            sa.select(
                model.bot_id,
                model.session_id,
                model.bot_name,
                model.platform,
                model.user_id,
                model.user_name,
                model.message_count,
                model.last_activity,
                model.metadata_role,
                model.metadata_timestamp,
            )
            .where(model.workspace_uuid == workspace)
            .order_by(model.last_activity.desc(), model.bot_id, model.session_id)
        )
        if bot_ids:
            query = query.where(model.bot_id.in_(bot_ids))
        grouped = {}
        matched = set()
        sender_ranks = {}
        needle = q.strip().casefold()
        async with self._session_scope(workspace) as session:
            rows = await session.execute(query)
            for row in rows:
                kind, _, identifier = row.session_id.partition('_')
                kind = kind.lower()
                if kind == 'groupmember':
                    member = parse_group_member_id(row.session_id)
                    if not member:
                        continue
                    kind, identifier = 'group', member[0]
                elif kind == 'group':
                    identifier = identifier.partition('#')[0]
                if kind not in ('person', 'group') or not identifier or (types and kind not in types):
                    continue
                launcher = f'{kind}_{identifier}'
                key = row.bot_id, launcher
                if key not in grouped:
                    grouped[key] = dict(
                        bot_uuid=row.bot_id,
                        bot_name=row.bot_name,
                        platform=row.platform,
                        session=launcher,
                        type=kind,
                        id=identifier,
                        display_name=None,
                        last_sender_name=None,
                        last_active=row.last_activity.isoformat(),
                        message_count=0,
                    )
                candidate = grouped[key]
                candidate['message_count'] += row.message_count
                rank = (row.metadata_role != 'assistant', row.metadata_timestamp or row.last_activity)
                if key not in sender_ranks or rank > sender_ranks[key]:
                    sender_ranks[key] = rank
                    candidate['display_name' if kind == 'person' else 'last_sender_name'] = row.user_name
                if not needle or any(
                    needle in value.casefold() for value in (launcher, row.user_id, row.user_name) if value
                ):
                    matched.add(key)
        candidates = [value for key, value in grouped.items() if key in matched]
        return candidates[offset : offset + limit], len(candidates)

    async def list_page(
        self, workspace: str, filters: SessionListFilter, limit: int, offset: int
    ) -> tuple[list[dict], int]:
        model = MonitoringSession
        conditions = [model.workspace_uuid == workspace]
        if filters.bot_ids:
            conditions.append(model.bot_id.in_(filters.bot_ids))
        if filters.pipeline_ids:
            conditions.append(model.pipeline_id.in_(filters.pipeline_ids))
        if filters.start_time is not None:
            conditions.append(model.last_activity >= filters.start_time)
        if filters.end_time is not None:
            conditions.append(model.last_activity <= filters.end_time)
        if filters.user_query and filters.user_query.strip():
            needle = filters.user_query.strip()
            conditions.append(
                sa.or_(
                    model.user_id.icontains(needle, autoescape=True),
                    model.user_name.icontains(needle, autoescape=True),
                )
            )
        if filters.launcher_id and filters.launcher_id.strip():
            raw_launcher = filters.launcher_id.strip()
            normalized = raw_launcher
            for prefix in ('group_', 'GROUP_', 'person_', 'PERSON_'):
                if raw_launcher.startswith(prefix) and len(raw_launcher) > len(prefix):
                    normalized = raw_launcher[len(prefix) :]
                    break
            escaped = normalized.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            conditions.append(
                sa.or_(
                    model.session_id.in_(
                        (
                            raw_launcher,
                            f'group_{normalized}',
                            f'GROUP_{normalized}',
                            f'person_{normalized}',
                            f'PERSON_{normalized}',
                        )
                    ),
                    model.session_id.startswith(f'groupmember_{len(normalized)}_{normalized}_', autoescape=True),
                    model.session_id.like(f'group_{escaped}#%', escape='\\'),
                    model.session_id.like(f'GROUP_{escaped}#%', escape='\\'),
                )
            )
        if filters.is_active is not None:
            conditions.append(model.is_active == filters.is_active)
        async with self._session_scope(workspace) as session:
            total = (
                await session.execute(sa.select(sa.func.count()).select_from(model).where(*conditions))
            ).scalar_one()
            rows = (
                (
                    await session.execute(
                        sa.select(*(getattr(model, field) for field in SUMMARY_FIELDS))
                        .where(*conditions)
                        .order_by(model.last_activity.desc(), model.bot_id, model.session_id)
                        .limit(limit)
                        .offset(offset)
                    )
                )
                .mappings()
                .all()
            )
        return [
            {key: value.isoformat() if isinstance(value, datetime.datetime) else value for key, value in row.items()}
            for row in rows
        ], total
