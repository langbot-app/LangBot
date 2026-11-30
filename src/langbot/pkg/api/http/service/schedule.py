"""Tenant-scoped scheduled task control service."""

from __future__ import annotations

import datetime as dt
import inspect
import uuid
from typing import Any

from ....schedule.parser import ScheduleSpec, parse_schedule
from ....schedule.schemas import validate_action_spec
from ....persistence.repositories.schedule import SchedulerRepository
from .tenant import TenantContext, require_workspace_uuid


def _value(row: Any, key: str, default: Any = None) -> Any:
    return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)


def _dump(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        data = dict(row)
    else:
        data = {column.name: getattr(row, column.name) for column in row.__table__.columns}
    # The dispatch index is an internal scheduler concern and never part of a
    # tenant API response.
    if 'action_spec_json' in data:
        data['action_spec'] = data.pop('action_spec_json')
    for key in ('created_at', 'updated_at', 'archived_at', 'run_at', 'next_run_at', 'last_run_at'):
        if isinstance(data.get(key), dt.datetime):
            data[key] = data[key].isoformat()
    return data


def _datetime(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return value
    return value


class ScheduleService:
    def __init__(self, ap: Any, *, repository: SchedulerRepository | Any | None = None):
        self.ap = ap
        self.repository = repository or SchedulerRepository(ap.persistence_mgr)
        self.max_tasks = int(getattr(ap, 'schedule_max_tasks', -1) or -1)

    @staticmethod
    def _schedule_values(data: dict[str, Any], *, now: dt.datetime | None = None) -> dict[str, Any]:
        values = dict(data)
        if 'run_at' in values:
            values['run_at'] = _datetime(values['run_at'])
        action = values.pop('action_spec', values.pop('action_spec_json', None))
        if action is None:
            raise ValueError('action_spec is required')
        validated = validate_action_spec(action)
        action_type = values.get('action_type', validated.type)
        if action_type != validated.type:
            raise ValueError('action_type does not match action_spec.type')
        values['action_type'] = action_type
        values['action_spec_json'] = validated.model_dump(mode='json')
        values.setdefault('name', '')
        if not values['name']:
            raise ValueError('name is required')
        values.setdefault('schedule_type', values.get('type'))
        values.pop('type', None)
        if not values.get('schedule_type'):
            raise ValueError('schedule_type is required')
        spec = parse_schedule(
            {
                key: values.get(key)
                for key in (
                    'schedule_type',
                    'cron_expression',
                    'interval_seconds',
                    'run_at',
                    'timezone',
                    'task_uuid',
                    'jitter_seconds',
                    'remaining_runs',
                    'misfire_policy',
                    'timeout_seconds',
                    'retry_policy',
                )
                if key in values
            },
            now=now or dt.datetime.now(dt.timezone.utc),
        )
        values['schedule_type'] = spec.schedule_type
        values['timezone'] = spec.timezone
        values['next_run_at'] = spec.next_run(dt.datetime.now(dt.timezone.utc))
        if spec.schedule_type == 'cron':
            values['cron_expression'] = spec.cron_expression
        elif spec.schedule_type == 'interval':
            values['interval_seconds'] = spec.interval_seconds
        else:
            values['run_at'] = spec.run_at
        return values

    async def list_schedules(
        self,
        context: TenantContext,
        status: str | None = None,
        owner_type: str | None = None,
        action_type: str | None = None,
        include_archived: bool = False,
    ) -> list[dict]:
        workspace_uuid = require_workspace_uuid(context)
        rows = await self.repository.list_tasks(workspace_uuid, include_archived=include_archived)
        return [
            _dump(row)
            for row in rows
            if (status is None or _value(row, 'status') == status)
            and (owner_type is None or _value(row, 'owner_type') == owner_type)
            and (action_type is None or _value(row, 'action_type') == action_type)
        ]

    async def get_schedule(self, context: TenantContext, schedule_uuid: str) -> dict | None:
        row = await self.repository.get_task(require_workspace_uuid(context), schedule_uuid)
        return _dump(row) if row is not None else None

    async def create_schedule(self, context: TenantContext, schedule_data: dict) -> dict:
        workspace_uuid = require_workspace_uuid(context)
        max_tasks = self.max_tasks
        try:
            from .workspace_limits import workspace_limits

            limits = await workspace_limits(self.ap, workspace_uuid)
            configured = limits.get('max_scheduled_tasks', limits.get('schedules.max'))
            if configured is not None:
                max_tasks = int(configured)
        except (ImportError, TypeError, ValueError):
            pass
        if max_tasks >= 0 and len(await self.list_schedules(context, include_archived=False)) >= max_tasks:
            raise ValueError(f'Maximum number of schedules ({max_tasks}) reached')
        values = self._schedule_values(schedule_data)
        row = await self.repository.create_task(workspace_uuid, values)
        return _dump(row)

    async def update_schedule(self, context: TenantContext, schedule_uuid: str, schedule_data: dict) -> dict:
        existing = await self.repository.get_task(require_workspace_uuid(context), schedule_uuid)
        if existing is None:
            return None
        values = dict(schedule_data)
        if any(
            key in values
            for key in ('schedule_type', 'type', 'cron_expression', 'interval_seconds', 'run_at', 'timezone')
        ):
            merged = _dump(existing)
            merged.update(values)
            values = self._schedule_values(merged)
        elif 'action_spec' in values or 'action_spec_json' in values:
            values = self._schedule_values({**_dump(existing), **values})
        row = await self.repository.update_task(require_workspace_uuid(context), schedule_uuid, values)
        return _dump(row) if row is not None else None

    async def pause_schedule(self, context: TenantContext, schedule_uuid: str) -> dict | None:
        row = await self.repository.pause_task(require_workspace_uuid(context), schedule_uuid)
        return _dump(row) if row is not None else None

    async def resume_schedule(
        self, context: TenantContext, schedule_uuid: str, run_at: dt.datetime | None = None
    ) -> dict | None:
        workspace_uuid = require_workspace_uuid(context)
        existing = await self.repository.get_task(workspace_uuid, schedule_uuid)
        if existing is None:
            return None
        if _value(existing, 'schedule_type') == 'once' and not run_at:
            due = _value(existing, 'run_at')
            if due is None or due <= dt.datetime.now(dt.timezone.utc).replace(tzinfo=None):
                raise ValueError('expired once schedules require a new run_at')
        row = await self.repository.resume_task(
            workspace_uuid, schedule_uuid, next_run_at=_datetime(run_at) or _value(existing, 'run_at')
        )
        return _dump(row) if row is not None else None

    async def archive_schedule(self, context: TenantContext, schedule_uuid: str) -> dict | None:
        row = await self.repository.archive_task(require_workspace_uuid(context), schedule_uuid)
        return _dump(row) if row is not None else None

    async def delete_schedule(self, context: TenantContext, schedule_uuid: str) -> bool:
        return await self.repository.delete_task(require_workspace_uuid(context), schedule_uuid)

    async def preview_schedule(self, context: TenantContext, schedule_data: dict, count: int = 5) -> dict:
        del context
        values = dict(schedule_data)
        values.setdefault('schedule_type', values.pop('type', None))
        if not values.get('schedule_type'):
            raise ValueError('schedule_type is required')
        spec_values = {
            'schedule_type': values['schedule_type'],
            'cron_expression': values.get('cron_expression', values.get('cron')),
            'interval_seconds': values.get('interval_seconds'),
            'run_at': _datetime(values.get('run_at')),
            'timezone': values.get('timezone', 'UTC'),
            'jitter_seconds': values.get('jitter_seconds', 0),
            'remaining_runs': values.get('remaining_runs'),
            'misfire_policy': values.get('misfire_policy', 'skip'),
            'timeout_seconds': values.get('timeout_seconds', 300),
        }
        spec = ScheduleSpec(**spec_values, task_uuid=values.get('uuid'))
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        return {
            'next_runs': [item.isoformat() for item in spec.preview_next_runs(count, now=now)],
            'warning': spec.last_calculation_warning,
        }

    async def trigger_schedule(self, context: TenantContext, schedule_uuid: str) -> dict:
        workspace_uuid = require_workspace_uuid(context)
        task = await self.repository.get_task(workspace_uuid, schedule_uuid)
        if task is None:
            return None
        occurrence_key = f'manual:{uuid.uuid4()}'
        trigger = getattr(self.repository, 'trigger_task', None)
        if callable(trigger):
            run = trigger(workspace_uuid, schedule_uuid, occurrence_key=occurrence_key)
            run = await run if inspect.isawaitable(run) else run
        else:
            run = await self.repository.claim_due(
                workspace_uuid,
                schedule_uuid,
                int(_value(task, 'schedule_version', 1)),
                _value(task, 'next_run_at') or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None),
                occurrence_key=occurrence_key,
            )
        if run is not None:
            scheduler = getattr(self.ap, 'scheduler_mgr', None)
            execute = getattr(scheduler, 'execute_run', None)
            if callable(execute):
                await execute(run, task)
        return _dump(run) if run is not None else None

    async def list_runs(self, context: TenantContext, schedule_uuid: str, limit: int = 50) -> list[dict]:
        method = getattr(self.repository, 'list_runs', None)
        if not callable(method):
            return []
        rows = method(require_workspace_uuid(context), schedule_uuid, limit=limit)
        rows = await rows if inspect.isawaitable(rows) else rows
        return [_dump(row) for row in rows or []]

    async def cancel_run(self, context: TenantContext, schedule_uuid: str, run_uuid: str) -> dict | None:
        method = getattr(self.repository, 'cancel_run', None)
        if not callable(method):
            return None
        row = method(require_workspace_uuid(context), schedule_uuid, run_uuid)
        row = await row if inspect.isawaitable(row) else row
        return _dump(row) if row is not None else None

    # Short names are convenient for direct callers and preserve the service
    # naming used by the Application API bindings.
    list = list_schedules
    get = get_schedule
    create = create_schedule
    update = update_schedule
    pause = pause_schedule
    resume = resume_schedule
    archive = archive_schedule
    delete = delete_schedule
    preview = preview_schedule
    trigger = trigger_schedule
    runs = list_runs
    run_cancel = cancel_run


__all__ = ['ScheduleService']
