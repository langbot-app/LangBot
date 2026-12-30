"""Workflow schedule projection and run-target fan-out helpers.

The workflow package is intentionally not imported here.  A workflow adapter
only needs to provide start-node dictionaries and a scheduler repository.
"""

from __future__ import annotations

import datetime as dt
import inspect
from collections.abc import Mapping, Sequence
from typing import Any

from .parser import parse_schedule


def _value(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


async def _await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _naive_utc(value: Any) -> Any:
    if isinstance(value, dt.datetime) and value.tzinfo:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


class WorkflowScheduleReconciler:
    """Project workflow start nodes into tenant-owned scheduled tasks."""

    def __init__(self, repository: Any):
        self.repository = repository

    @staticmethod
    def _node_id(node: Any) -> str:
        value = _value(node, 'start_step_id') or _value(node, 'step_id') or _value(node, 'id')
        value = str(value or '').strip()
        if not value:
            raise ValueError('workflow start node requires start_step_id')
        return value

    @staticmethod
    def _schedule_data(node: Any) -> dict[str, Any]:
        nested = _value(node, 'schedule')
        data = dict(nested) if isinstance(nested, Mapping) else {}
        if isinstance(node, Mapping):
            data = {**node, **data}
        else:
            for name in (
                'schedule_type',
                'type',
                'cron_expression',
                'cron',
                'interval_seconds',
                'run_at',
                'timezone',
                'jitter_seconds',
                'remaining_runs',
                'misfire_policy',
                'timeout_seconds',
            ):
                value = _value(node, name)
                if value is not None:
                    data[name] = value
        data.setdefault('schedule_type', data.get('type'))
        if data.get('cron_expression') is None and data.get('cron') is not None:
            data['cron_expression'] = data['cron']
        return data

    @staticmethod
    def _next_run_at(parsed: Any, node: Any, existing: Any, now: dt.datetime) -> dt.datetime | None:
        """Keep the pending occurrence when the schedule itself did not change.

        Saving a workflow for any other reason (a renamed step, a new prompt)
        must not push an interval schedule's next run out by a full period.
        """
        if existing is not None and _value(existing, 'status') == 'active':
            pending = _value(existing, 'next_run_at')

            same = all(
                _naive_utc(_value(existing, key)) == _naive_utc(getattr(parsed, key))
                for key in ('schedule_type', 'cron_expression', 'interval_seconds', 'timezone', 'run_at')
            )
            if same and isinstance(pending, dt.datetime):
                aware = pending if pending.tzinfo else pending.replace(tzinfo=dt.timezone.utc)
                if aware > now:
                    return pending
        explicit = _value(node, 'next_run_at')
        if isinstance(explicit, dt.datetime):
            return explicit
        return parsed.next_run(now)

    @classmethod
    def _task_values(
        cls,
        workspace_uuid: str,
        workflow_uuid: str,
        node: Any,
        source_revision: int | None,
        existing: Any = None,
    ) -> dict[str, Any]:
        step_id = cls._node_id(node)
        data = cls._schedule_data(node)
        schedule_type = data.get('schedule_type')
        if not schedule_type:
            raise ValueError(f'workflow start node {step_id!r} requires a schedule_type')
        now = dt.datetime.now(dt.timezone.utc)
        # An explicit resume replaces the pending instant until the start is
        # removed or its time changes in the workflow definition.
        if (
            schedule_type == 'once'
            and _value(existing, 'schedule_type') == 'once'
            and _value(existing, 'status') != 'archived'
            and _value(existing, 'user_overridden_schedule')
        ):
            data['run_at'] = _value(existing, 'run_at')
        # An admitted occurrence may have elapsed since the last workflow save.
        # Only a new or rescheduled occurrence must still be in the future.
        same_once = (
            schedule_type == 'once'
            and _value(existing, 'schedule_type') == 'once'
            and _value(existing, 'status') in ('active', 'paused', 'completed')
            and _naive_utc(data.get('run_at')) == _naive_utc(_value(existing, 'run_at'))
        )
        parsed = parse_schedule(
            {
                key: data.get(key)
                for key in (
                    'schedule_type',
                    'cron_expression',
                    'interval_seconds',
                    'run_at',
                    'timezone',
                    'jitter_seconds',
                    'remaining_runs',
                    'misfire_policy',
                    'timeout_seconds',
                )
                if data.get(key) is not None
            },
            now=None if same_once else now,
        )
        action = _value(node, 'action_spec') or {
            'type': 'workflow',
            'workflow_uuid': workflow_uuid,
            'start_step_id': step_id,
            'targets': list(_value(node, 'targets', []) or []),
        }
        action = dict(action)
        action.setdefault('type', 'workflow')
        action.setdefault('workflow_uuid', workflow_uuid)
        action.setdefault('start_step_id', step_id)
        action.setdefault('targets', list(_value(node, 'targets', []) or []))
        values = {
            'workspace_uuid': workspace_uuid,
            'owner_type': 'workflow',
            'owner_ref': workflow_uuid,
            'owner_key': step_id,
            'name': str(_value(node, 'name') or f'Workflow {workflow_uuid}:{step_id}')[:255],
            'description': str(_value(node, 'description') or ''),
            'schedule_type': parsed.schedule_type,
            'cron_expression': parsed.cron_expression,
            'interval_seconds': parsed.interval_seconds,
            'run_at': parsed.run_at,
            'timezone': parsed.timezone,
            'jitter_seconds': parsed.jitter_seconds,
            'remaining_runs': parsed.remaining_runs,
            'misfire_policy': parsed.misfire_policy,
            'timeout_seconds': parsed.timeout_seconds,
            'next_run_at': cls._next_run_at(parsed, node, existing, now),
            'action_type': 'workflow',
            'action_spec_json': action,
            'source_revision': source_revision,
            'enabled': True,
            'status': 'active',
            'archive_reason': None,
            'archived_at': None,
        }
        if same_once:
            # The scheduler owns completion, manual pause and overdue misfires.
            for key in ('status', 'enabled', 'next_run_at'):
                values[key] = _value(existing, key)
        elif existing is not None and bool(_value(existing, 'manual_paused', False)):
            values['manual_paused'] = True
            # Restoring a removed start makes the task visible without resuming it.
            if _value(existing, 'archive_reason') == 'workflow_start_deleted':
                values['status'] = 'paused'
            else:
                values['status'] = _value(existing, 'status', 'paused')
                values['enabled'] = bool(_value(existing, 'enabled', True))
                values['archive_reason'] = _value(existing, 'archive_reason')
                values['archived_at'] = _value(existing, 'archived_at')
            values['next_run_at'] = None
        return values

    async def _update_start(self, workspace_uuid, workflow_uuid, node, source_revision, row):
        updater = getattr(self.repository, 'update_task', None)
        if not callable(updater):
            raise RuntimeError('scheduler repository does not support task updates')
        task_uuid = _value(row, 'uuid')

        async def project(current):
            revision = _value(current, 'source_revision')
            if source_revision is not None and revision is not None and int(revision) > source_revision:
                return current
            values = self._task_values(workspace_uuid, workflow_uuid, node, source_revision, current)
            values.pop('workspace_uuid', None)
            version = _value(current, 'schedule_version')
            guard = {'expected_version': version} if version is not None else {}
            return await _await(updater(workspace_uuid, task_uuid, values, **guard))

        try:
            return await project(row)
        except ValueError as exc:
            if getattr(exc, 'code', None) != 'config_conflict':
                raise
            # A pause, resume or dispatch committed after list_tasks. Recompute
            # once from that state, still guarding against another concurrent edit.
            current = await _await(self.repository.get_task(workspace_uuid, task_uuid))
            if current is None or (_value(current, 'status') == 'archived' and _value(row, 'status') != 'archived'):
                raise
            return await project(current)

    async def reconcile_workflow(
        self,
        workspace_uuid: str,
        workflow_uuid: str,
        start_nodes: Sequence[Any],
        *,
        source_revision: int | None = None,
    ) -> list[Any]:
        list_tasks = getattr(self.repository, 'list_tasks', None)
        existing_rows = await _await(list_tasks(workspace_uuid, include_archived=True)) if callable(list_tasks) else []
        existing = {
            str(_value(row, 'owner_key')): row
            for row in existing_rows or []
            if _value(row, 'owner_type') == 'workflow' and _value(row, 'owner_ref') == workflow_uuid
        }
        if source_revision is not None and any(
            _value(row, 'source_revision') is not None and int(_value(row, 'source_revision')) > source_revision
            for row in existing.values()
        ):
            return list(existing.values())

        projected: list[Any] = []
        seen: set[str] = set()
        for node in start_nodes:
            step_id = self._node_id(node)
            seen.add(step_id)
            row = existing.get(step_id)
            if row is None:
                creator = getattr(self.repository, 'create_task', None)
                if not callable(creator):
                    raise RuntimeError('scheduler repository does not support task creation')
                values = self._task_values(workspace_uuid, workflow_uuid, node, source_revision)
                result = await _await(creator(workspace_uuid, values))
            else:
                result = await self._update_start(workspace_uuid, workflow_uuid, node, source_revision, row)
            projected.append(result)

        archive = getattr(self.repository, 'archive_task', None)
        if callable(archive):
            for step_id, row in existing.items():
                if step_id not in seen and _value(row, 'status') != 'archived':
                    await _await(
                        archive(
                            workspace_uuid,
                            _value(row, 'uuid'),
                            reason='workflow_start_deleted',
                        )
                    )
        return projected

    async def fan_out_targets(
        self,
        workspace_uuid: str,
        run_uuid: str,
        targets: Sequence[Mapping[str, Any]],
    ) -> list[Any]:
        writer = getattr(self.repository, 'create_run_targets', None)
        if not callable(writer):
            writer = getattr(self.repository, 'write_run_targets', None)
        if not callable(writer):
            raise RuntimeError('scheduler repository does not support run target fan-out')
        normalized = [
            {
                'target_index': index,
                'target_type': str(target.get('type') or target.get('target_type') or ''),
                'target_id': str(target.get('id') or target.get('target_id') or ''),
                'status': 'pending',
            }
            for index, target in enumerate(targets)
        ]
        return list(await _await(writer(workspace_uuid, run_uuid, normalized)) or [])

    write_run_targets = fan_out_targets
    fan_out = fan_out_targets


__all__ = ['WorkflowScheduleReconciler']
