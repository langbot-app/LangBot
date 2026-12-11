"""Reminders set inside a chat: scheduled tasks owned by one conversation.

The conversation, the processor and the requester always come from the Host
(the frozen run, or the command event); callers never name another chat.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

from ....schedule import reminders
from ....schedule.schemas import validate_action_spec
from . import schedule_usage

OWNER_TYPE = 'conversation'
ID_LENGTH = 8
KEEP_FINISHED = 20


class ReminderDenied(PermissionError):
    """The caller may not do this; the message is safe to show."""


@dataclasses.dataclass(frozen=True, slots=True)
class ReminderScope:
    """One chat and who is asking there, resolved by the Host."""

    workspace_uuid: str
    bot_uuid: str
    target_type: str  # person | group
    target_id: str
    actor_id: str | None
    is_admin: bool
    processor: dict[str, Any] = dataclasses.field(default_factory=lambda: {'mode': 'route'})
    chain_depth: int = 0

    @property
    def conversation_id(self) -> str:
        return f'{self.target_type}_{self.target_id}'

    @property
    def owner_ref(self) -> str:
        return f'{self.bot_uuid}:{self.conversation_id}'

    @property
    def manages_all(self) -> bool:
        # A private chat belongs to the person in it.
        return self.target_type == 'person' or self.is_admin


def describe(task: Any) -> str:
    """When a reminder runs, without depending on a UI language."""
    zone = reminders.zone_of(task.timezone)
    if task.schedule_type == 'once':
        local = task.run_at.replace(tzinfo=dt.timezone.utc).astimezone(zone)
        return f'{local:%Y-%m-%d %H:%M} ({task.timezone})'
    if task.schedule_type == 'interval':
        return f'every {task.interval_seconds // 60} min'
    return f'cron {task.cron_expression} ({task.timezone})'


def _next_local(task: Any) -> str | None:
    if task.next_run_at is None:
        return None
    return f'{task.next_run_at.replace(tzinfo=dt.timezone.utc).astimezone(reminders.zone_of(task.timezone)):%Y-%m-%d %H:%M}'


def reminder_data(task: Any) -> dict[str, Any]:
    action = task.action_spec_json or {}
    target = action.get('target') or {}
    return {
        'id': task.uuid[:ID_LENGTH],
        'task_uuid': task.uuid,
        'bot_uuid': action.get('bot_uuid'),
        'conversation_id': f'{target.get("target_type")}_{target.get("target_id")}',
        'instruction': action.get('instruction'),
        'status': task.status,
        'when': describe(task),
        'next_run': _next_local(task),
        'timezone': task.timezone,
        'remaining_runs': task.remaining_runs,
    }


class ReminderService:
    def __init__(self, ap: Any):
        self.ap = ap

    @property
    def repository(self) -> Any:
        return self.ap.schedule_service.repository

    # ---------------------------------------------------------------- scopes

    async def _is_admin(self, workspace_uuid, bot_uuid, target_type, target_id, actor_id) -> bool:
        if target_type != 'group' or not actor_id:
            return False
        return await self.ap.cmd_mgr.is_admin(workspace_uuid, bot_uuid, 'group', target_id, actor_id)

    async def scope_for_run(self, workspace_uuid: str, run_id: str, *, processor_uuid: str) -> ReminderScope:
        """The chat of one active run, from its frozen Host session."""
        registry = getattr(getattr(self.ap, 'agent_run_orchestrator', None), '_session_registry', None)
        session = await registry.get(run_id) if registry is not None else None
        authorization = (session or {}).get('authorization') or {}
        if session is None or authorization.get('workspace_id') != workspace_uuid:
            raise ReminderDenied('This run is not active in a chat')
        if authorization.get('processor_id') != processor_uuid:
            raise ReminderDenied('This run belongs to another processor')
        platform = authorization.get('platform_context') or {}
        delivery = platform.get('delivery') or {}
        target = delivery.get('reply_target') or {}
        bot_uuid = authorization.get('bot_id')
        target_type, target_id = target.get('target_type'), target.get('target_id')
        if (
            delivery.get('surface') == 'webui'
            or not bot_uuid
            or target_type not in {'person', 'group'}
            or not target_id
        ):
            raise ReminderDenied('Reminders need a chat on a platform bot')
        target_id = str(target_id)
        scheduled = platform.get('event_type') == 'schedule.triggered'
        data = (platform.get('data') or {}).get('schedule') or {} if scheduled else {}
        actor_id = None if scheduled else (platform.get('actor') or {}).get('actor_id')
        actor_id = str(actor_id) if actor_id is not None else None
        kind = authorization.get('processor_type')
        if kind in {'agent', 'event_processor'}:
            processor = {'mode': 'agent', 'agent_uuid': processor_uuid}
        elif kind == 'pipeline':
            processor = {'mode': 'pipeline', 'pipeline_uuid': processor_uuid}
        else:
            processor = {'mode': 'route'}
        return ReminderScope(
            workspace_uuid,
            str(bot_uuid),
            target_type,
            target_id,
            actor_id,
            await self._is_admin(workspace_uuid, str(bot_uuid), target_type, target_id, actor_id),
            processor,
            int(data.get('trigger_depth') or 0) + 1 if scheduled else 0,
        )

    # --------------------------------------------------------------- actions

    async def _rows(self, scope: ReminderScope, *, include_archived: bool = False) -> list[Any]:
        return [
            row
            for row in await self.repository.list_tasks(scope.workspace_uuid, include_archived=include_archived)
            if row.owner_type == OWNER_TYPE and row.owner_ref == scope.owner_ref
        ]

    async def create(
        self,
        scope: ReminderScope,
        *,
        instruction: str,
        at: str | None = None,
        after: str | None = None,
        every_minutes: int | None = None,
        cron: str | None = None,
        timezone: str | None = None,
        user_request_excerpt: str | None = None,
        allow_skip: bool = True,
        max_fires: int | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        if len(scope.owner_ref) > 255:
            raise ValueError('This chat cannot have reminders')
        if scope.chain_depth >= reminders.MAX_CHAIN_DEPTH:
            raise ReminderDenied('A reminder may not keep setting further reminders by itself')
        if not instruction.strip() or len(instruction) > 2000:
            raise ValueError('instruction must be 1 to 2000 characters')
        from ....i18n.workspace import get_workspace_timezone

        zone = timezone or await get_workspace_timezone(self.ap, scope.workspace_uuid)
        now = dt.datetime.now(dt.timezone.utc)
        fields = reminders.reminder_schedule(
            at=at, after=after, every_minutes=every_minutes, cron=cron, timezone_name=zone, now=now
        )
        repeating = fields['schedule_type'] != 'once'
        if repeating and not scope.manages_all:
            raise ReminderDenied('Only bot administrators can set repeating reminders in a group')
        expires = reminders.parse_instant(expires_at, zone) if expires_at else None
        if expires is not None and expires <= now:
            raise ValueError('expires_at has already passed')

        rows = await self._rows(scope, include_archived=True)
        active = [row for row in rows if row.status in {'active', 'paused', 'needs_rebind'}]
        if len(active) >= reminders.MAX_PER_CONVERSATION:
            raise ValueError(f'This chat already has {reminders.MAX_PER_CONVERSATION} reminders; cancel one first')
        workspace_rows = await self.repository.list_tasks(scope.workspace_uuid, include_archived=False)
        if (
            sum(row.owner_type == OWNER_TYPE and row.status in {'active', 'paused'} for row in workspace_rows)
            >= reminders.MAX_PER_WORKSPACE
        ):
            raise ValueError('This workspace has too many reminders')

        action = validate_action_spec(
            {
                'type': 'conversation',
                'bot_uuid': scope.bot_uuid,
                'target': {'target_type': scope.target_type, 'target_id': scope.target_id},
                'processor': scope.processor,
                'instruction': instruction.strip(),
                'allow_skip': allow_skip,
                'instruction_author': 'agent',
                'reminder': {
                    'creator_id': scope.actor_id,
                    'user_request_excerpt': (user_request_excerpt or '').strip()[:200] or None,
                    'chain_depth': scope.chain_depth,
                    'expires_at': expires.isoformat() if expires else None,
                    # A clock time (cron, once) is what the user asked for; "every N
                    # minutes" is open-ended and must not disturb people at night.
                    'quiet_hours': fields['schedule_type'] == 'interval',
                },
            }
        ).model_dump(mode='json')
        values = self.ap.schedule_service._schedule_values(
            {
                **fields,
                'name': instruction.strip().splitlines()[0][:60],
                'action_spec': action,
                **({'remaining_runs': max_fires} if max_fires and repeating else {}),
            },
            now=now,
        )
        values.update(
            owner_type=OWNER_TYPE,
            owner_ref=scope.owner_ref,
            owner_key=None,
            # A reminder LangBot could not send on time is still worth sending once.
            misfire_policy='fire_once' if not repeating else 'skip',
        )
        values.pop('retry_policy', None)
        task = await self.repository.create_task(scope.workspace_uuid, values)
        finished = [row for row in rows if row.status in {'completed', 'archived'}]
        for row in finished[KEEP_FINISHED:]:  # list_tasks is newest first
            await self.repository.delete_task(scope.workspace_uuid, row.uuid)
        schedule_usage.reminder_changed(
            self.ap, scope.workspace_uuid, 'create', by='agent', cadence=fields['schedule_type']
        )
        data = reminder_data(task)
        data['confirmation'] = f'Reminder {data["id"]} is set: {data["when"]}; next run {data["next_run"]} ({zone}).'
        return data

    async def list(self, scope: ReminderScope) -> list[dict[str, Any]]:
        return [reminder_data(row) for row in await self._rows(scope) if row.status in {'active', 'paused'}]

    async def _selected(self, scope: ReminderScope, reminder_id: str) -> list[Any]:
        rows = [row for row in await self._rows(scope) if row.status in {'active', 'paused'}]
        own = [row for row in rows if scope.manages_all or self._creator(row) == scope.actor_id]
        if reminder_id == 'all':
            return own
        wanted = reminder_id.strip().lower()
        matches = [row for row in rows if len(wanted) >= 4 and row.uuid.startswith(wanted)]
        if len(matches) != 1:
            raise ValueError('No such reminder in this chat')
        if matches[0] not in own:
            raise ReminderDenied('Only the person who set this reminder or a bot administrator can change it')
        return matches

    @staticmethod
    def _creator(row: Any) -> str | None:
        # None never equals a requester: an unknown actor owns nothing.
        creator = ((row.action_spec_json or {}).get('reminder') or {}).get('creator_id')
        return creator or ''

    async def cancel(self, scope: ReminderScope, reminder_id: str, *, by: str = 'agent') -> int:
        rows = await self._selected(scope, reminder_id)
        for row in rows:
            await self.repository.archive_task(scope.workspace_uuid, row.uuid, reason='reminder_cancelled')
        schedule_usage.reminder_changed(self.ap, scope.workspace_uuid, 'cancel', by=by, amount=len(rows))
        return len(rows)

    async def set_paused(self, scope: ReminderScope, paused: bool, *, by: str = 'command') -> int:
        """Silence or resume every reminder the requester may manage in this chat."""
        rows = [row for row in await self._selected(scope, 'all') if (row.status == 'active') == paused]
        changed = 0
        for row in rows:
            if paused:
                await self.repository.pause_task(scope.workspace_uuid, row.uuid)
            else:
                try:
                    await self.ap.schedule_service.resume_schedule(scope.workspace_uuid, row.uuid)
                except ValueError:
                    # A one-time reminder whose moment passed while silenced is over.
                    await self.repository.archive_task(scope.workspace_uuid, row.uuid, reason='reminder_missed')
                    continue
            changed += 1
        schedule_usage.reminder_changed(
            self.ap, scope.workspace_uuid, 'pause' if paused else 'resume', by=by, amount=changed
        )
        return changed

    # ------------------------------------------------------- member management

    async def list_for_workspace(self, workspace_uuid, bot_uuid=None, conversation_id=None) -> list[dict[str, Any]]:
        rows = await self.repository.list_tasks(workspace_uuid, include_archived=False)
        items = [reminder_data(r) for r in rows if r.owner_type == OWNER_TYPE and r.status in {'active', 'paused'}]
        return [
            item
            for item in items
            if (not bot_uuid or item['bot_uuid'] == bot_uuid)
            and (not conversation_id or item['conversation_id'] == conversation_id)
        ]

    async def cancel_for_workspace(self, workspace_uuid: str, reminder_id: str, *, by: str = 'other') -> int:
        matches = [
            row
            for row in await self.repository.list_tasks(workspace_uuid, include_archived=False)
            if row.owner_type == OWNER_TYPE and len(reminder_id) >= ID_LENGTH and row.uuid.startswith(reminder_id)
        ]
        if len(matches) != 1:
            raise ValueError('No such reminder')
        await self.repository.archive_task(workspace_uuid, matches[0].uuid, reason='reminder_cancelled')
        schedule_usage.reminder_changed(self.ap, workspace_uuid, 'cancel', by=by)
        return 1
