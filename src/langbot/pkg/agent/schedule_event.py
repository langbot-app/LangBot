"""The ``schedule.triggered`` system event a scheduled task sends into a conversation.

A due scheduled task is not a user message: the Runner receives an event with
no input, the instruction in ``data`` and the trigger time in the task's time
zone, and decides itself whether to speak.
"""

from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot_plugin.api.entities.builtin.runner.event import ActorContext, SubjectContext
from langbot_plugin.api.entities.builtin.runner.input import AgentInput

from ..utils.execution_lease import terminal_run_outcome
from .runner.errors import RunnerExecutionError
from .runner.host_models import AgentEventEnvelope

EVENT_TYPE = 'schedule.triggered'
EVENT_SOURCE = 'scheduler'
NO_REPLY = '[NO_REPLY]'
INSTRUCTION_AUTHORS = ('member', 'agent', 'end_user')
_WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')


@dataclass
class ScheduledRunObserver:
    """Keep the terminal signal that the message-only stream omits."""

    run_id: str | None = None
    cancelled: bool = False

    def on_created(self, run_id: str) -> None:
        self.run_id = run_id

    async def observe(self, result: dict) -> None:
        if not self.run_id and result.get('run_id'):
            self.run_id = str(result['run_id'])
        status, _ = terminal_run_outcome(result.get('type'), result.get('data'))
        if status == 'cancelled':
            self.cancelled = True

    async def collect(self, stream: typing.AsyncIterable[typing.Any]) -> list[typing.Any]:
        """Collect replies while preserving cancellation recorded by the run ledger."""
        try:
            return [item async for item in stream]
        except RunnerExecutionError as exc:
            # The normalizer raises for run.failed even when its code means cancellation.
            if not self.cancelled or exc.error_code != 'cancelled':
                raise
            return []


def conversation_id_for(target_type: str, target_id: str) -> str:
    """The conversation id real chats use for a reply target (``group_x`` / ``person_x``)."""
    return f'{target_type}_{target_id}'


def _zone(name: str | None) -> dt.tzinfo:
    try:
        return ZoneInfo(name or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


def _aware(value: typing.Any) -> dt.datetime | None:
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, dt.datetime):
        return None
    # Scheduler timestamps are stored as naive UTC.
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _describe(local: dt.datetime, timezone_name: str) -> str:
    return f'{local.strftime("%Y-%m-%d %H:%M")} ({_WEEKDAYS[local.weekday()]}, {timezone_name})'


def is_skip(text: str | None) -> bool:
    """Whether a Runner answer means "say nothing now"."""
    stripped = (text or '').strip()
    return not stripped or stripped == NO_REPLY


def build_schedule_event(
    *,
    workspace_uuid: str,
    task_uuid: str,
    run_uuid: str,
    task_name: str,
    trigger_source: str,
    scheduled_for: typing.Any,
    timezone_name: str,
    instruction: str,
    instruction_author: str = 'member',
    allow_skip: bool = True,
    bot_uuid: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    origin_schedule_task_uuid: str | None = None,
    trigger_depth: int = 0,
    now: dt.datetime | None = None,
    extra: dict[str, typing.Any] | None = None,
) -> AgentEventEnvelope:
    """Build the system event; it carries no user input and never impersonates a user."""
    if instruction_author not in INSTRUCTION_AUTHORS:
        raise ValueError(f'unsupported instruction author: {instruction_author}')
    zone = _zone(timezone_name)
    fired = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    planned = _aware(scheduled_for) or fired
    planned_local = planned.astimezone(zone)
    fired_local = fired.astimezone(zone)
    has_target = bool(target_type and target_id)
    conversation_id = conversation_id_for(str(target_type), str(target_id)) if has_target else f'schedule_{task_uuid}'
    data: dict[str, typing.Any] = {
        'schedule': {
            'task_uuid': task_uuid,
            'run_uuid': run_uuid,
            'name': task_name,
            'source': trigger_source,
            'origin_task_uuid': origin_schedule_task_uuid or task_uuid,
            'trigger_depth': trigger_depth,
        },
        'trigger': {
            'scheduled_for': planned_local.isoformat(timespec='seconds'),
            'fired_at': fired_local.isoformat(timespec='seconds'),
            'late_seconds': max(0, int((fired - planned).total_seconds())),
            'description': _describe(planned_local, timezone_name),
        },
        'now': {
            'local': fired_local.isoformat(timespec='seconds'),
            'timezone': timezone_name,
            'weekday': _WEEKDAYS[fired_local.weekday()],
        },
        'instruction': instruction,
        'instruction_author': instruction_author,
        'allow_skip': allow_skip,
        **(extra or {}),
    }
    return AgentEventEnvelope(
        event_id=f'schedule:{run_uuid}',
        event_type=EVENT_TYPE,
        event_time=int(fired.timestamp()),
        source=EVENT_SOURCE,
        source_event_type=EVENT_TYPE,
        bot_id=bot_uuid,
        workspace_id=workspace_uuid,
        conversation_id=conversation_id,
        actor=ActorContext(actor_type='system', actor_id='scheduler', actor_name=task_name or 'Scheduled task'),
        subject=SubjectContext(
            subject_type='conversation' if has_target else 'schedule',
            subject_id=conversation_id,
            data={'launcher_type': target_type, 'launcher_id': target_id} if has_target else {},
        ),
        input=AgentInput(),
        delivery=DeliveryContext(
            surface='scheduler',
            automatic_reply=False,
            supports_streaming=False,
            reply_target={'target_type': target_type, 'target_id': target_id} if has_target else None,
        ),
        data=data,
    )


__all__ = ['EVENT_TYPE', 'NO_REPLY', 'build_schedule_event', 'conversation_id_for', 'is_skip']
