"""What product telemetry learns about scheduled tasks.

Only codes LangBot defines itself leave these functions: action types, owner
kinds, trigger sources, outcomes, reason codes, cadence kinds and duration
buckets. Task names, instructions, prompts, targets, cron expressions, ids and
error messages never do, and anything unknown becomes ``other``. Telemetry must
never change what it observes, so every entry point is safe.
"""

from __future__ import annotations

import datetime as dt
import functools
from typing import Any

from ....telemetry import usage
from ...context import PrincipalType

# Bucket limits and labels of a duration (the same as workflow and assistant runs).
SECONDS = ((1, 10, 60, 300), usage.SPAN)


def never_raises(fn):
    @functools.wraps(fn)
    def observed(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None

    return observed


def _value(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def _naive(value: Any) -> dt.datetime | None:
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, dt.datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def by(context) -> str:
    """Who changed a task: a member in the WebUI, the assistant, an API key, a plugin or a running agent."""
    if usage.actor.get() == 'assistant':
        return 'assistant'
    principal = getattr(context, 'principal', None)
    kind = getattr(principal, 'principal_type', None)
    if kind is PrincipalType.PLUGIN and getattr(principal, 'run_id', None) is None:
        return 'plugin'
    return {
        PrincipalType.ACCOUNT: 'webui',
        PrincipalType.API_KEY: 'api',
        PrincipalType.PLUGIN: 'agent',
        PrincipalType.PROCESSOR: 'agent',
    }.get(kind, 'other')


def run_observer(ap):
    """The ``SchedulerEngine.run_observer`` that counts finished runs."""

    @never_raises
    def observe(task, run, status, reason, *, seconds=None, circuit_opened=False) -> None:
        workspace = _value(run, 'workspace_uuid') or _value(task, 'workspace_uuid')
        action = _value(task, 'action_type', '') or ''
        outcome = 'ok' if status == 'completed' else status
        trigger = _value(run, 'trigger_source', '') or ''
        usage.inc(
            ap,
            workspace,
            'schedule.run',
            action=action,
            owner=_value(task, 'owner_type', '') or '',
            trigger=trigger,
            outcome=outcome,
            reason='' if outcome == 'ok' else reason or '',
        )
        if seconds is not None:
            lag = ''
            scheduled, started = _naive(_value(run, 'scheduled_for')), _naive(_value(run, 'started_at'))
            if trigger == 'schedule' and scheduled and started:
                lag = usage.bucket(max(0.0, (started - scheduled).total_seconds()), *SECONDS)
            usage.inc(ap, workspace, 'schedule.size', action=action, dur=usage.bucket(seconds, *SECONDS), lag=lag)
        if circuit_opened:
            usage.inc(ap, workspace, 'schedule.circuit', action=action)

    return observe


@never_raises
def task_changed(ap, context, workspace: str, op: str, row: Any) -> None:
    """A task was created, edited, paused, resumed, archived, deleted, triggered or had a run cancelled."""
    if row is None or _value(row, 'owner_type') == 'conversation':
        # Reminders set in chats are counted by ``reminder_changed``.
        return
    usage.inc(
        ap,
        workspace,
        'schedule.manage',
        op=op,
        action=_value(row, 'action_type', '') or '',
        cadence=_value(row, 'schedule_type', '') or '',
        by=by(context),
    )


@never_raises
def reminder_changed(ap, workspace: str, op: str, *, by: str, cadence: str = '', amount: int = 1) -> None:
    """A chat reminder was set, cancelled, silenced or resumed."""
    if amount > 0:
        usage.inc(ap, workspace, 'schedule.reminder', amount, op=op, cadence=cadence, by=by)
