"""Cron, interval and one-shot schedule calculations.

This module deliberately uses only the Python standard library.  Cron values
are evaluated in local time and converted back to naive UTC at the boundary.
"""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_MONTHS = {name: value for value, name in enumerate(calendar.month_abbr) if name}
_MONTHS.update({name: value for value, name in enumerate(calendar.month_name) if name})
_MONTHS.update({name.upper(): value for name, value in list(_MONTHS.items())})
_DAYS = {'SUN': 0, 'MON': 1, 'TUE': 2, 'WED': 3, 'THU': 4, 'FRI': 5, 'SAT': 6}
_DAYS.update({name[:3].lower().upper(): value for name, value in zip(calendar.day_name, range(1, 8))})
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_NAME_FIELDS = ({}, {}, {}, _MONTHS, _DAYS)
_MULTISPACE = re.compile(r'\s+')


def _utc_naive(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def next_every_slot(every: int, timezone_name: str, after: dt.datetime | None = None) -> dt.datetime:
    """Next UTC instant whose local minute-of-day is a multiple of ``every``."""
    try:
        zone = ZoneInfo(timezone_name or 'UTC')
    except (ValueError, ZoneInfoNotFoundError):
        zone = dt.timezone.utc
    instant = (
        _utc_naive(after or dt.datetime.now(dt.timezone.utc))
        .replace(tzinfo=dt.timezone.utc)
        .replace(second=0, microsecond=0)
    )
    local = instant.astimezone(zone)
    minute = local.hour * 60 + local.minute
    wait = min(every - minute % every, 1440 - minute)
    candidate = instant + dt.timedelta(minutes=wait)
    if candidate.astimezone(zone).utcoffset() == local.utcoffset():
        return candidate

    # A clock change can skip or repeat slots. Walk real minutes only in that case.
    while True:
        instant += dt.timedelta(minutes=1)
        local = instant.astimezone(zone)
        if (local.hour * 60 + local.minute) % every == 0:
            return instant


def _parse_field(raw: str, index: int) -> frozenset[int]:
    low, high = _FIELD_RANGES[index]
    values: set[int] = set()
    for item in raw.split(','):
        item = item.strip()
        if not item:
            raise ValueError('cron contains an empty list item')
        step = 1
        has_step = '/' in item
        if has_step:
            item, step_raw = item.split('/', 1)
            try:
                step = int(step_raw)
            except ValueError as exc:
                raise ValueError(f'invalid cron step {step_raw!r}') from exc
            if step <= 0:
                raise ValueError('cron step must be positive')
        if item == '*':
            start, end = low, high
        elif '-' in item:
            start_raw, end_raw = item.split('-', 1)
            end = _field_value(end_raw, index)
            start = _field_value(start_raw, index, range_end=end)
            if end < start:
                raise ValueError('cron ranges must be ascending')
        else:
            start = _field_value(item, index)
            # 5/15 starts at 5 and repeats to the end of the field, as cron does.
            end = high if has_step else start
        if start < low or end > high:
            raise ValueError(f'cron value {start}-{end} outside {low}-{high}')
        values.update(range(start, end + 1, step))
    if index == 4 and 7 in values:
        values.remove(7)
        values.add(0)
    return frozenset(values)


def _field_value(raw: str, index: int, *, range_end: int | None = None) -> int:
    token = raw.strip()
    value = _NAME_FIELDS[index].get(token.upper())
    if value is not None:
        # A named Sunday can also mean 0 at the start of an ascending range.
        # Keep 7 when the range already ends on 7 (SUN-SUN or SUN-7).
        if index == 4 and value == 7 and range_end is not None and range_end < value:
            return 0
        return value
    try:
        return int(token)
    except ValueError as exc:
        raise ValueError(f'invalid cron value {raw!r}') from exc


@dataclass(frozen=True, slots=True)
class CronExpression:
    expression: str
    minute: frozenset[int]
    hour: frozenset[int]
    day_of_month: frozenset[int]
    month: frozenset[int]
    day_of_week: frozenset[int]

    @classmethod
    def parse(cls, expression: str) -> 'CronExpression':
        fields = _MULTISPACE.split(expression.strip())
        if len(fields) != 5:
            raise ValueError('cron expression must contain exactly five fields')
        parsed = tuple(_parse_field(value, i) for i, value in enumerate(fields))
        return cls(expression.strip(), *parsed)

    def _matches_day(self, value: dt.date) -> bool:
        dom = value.day in self.day_of_month
        dow = (value.weekday() + 1) % 7 in self.day_of_week
        # Match workflow.triggers.cron_matches: only a literal * makes a day
        # field unrestricted, not an explicit expression covering every value.
        dom_field, _, dow_field = self.expression.split()[2:]
        return dom and dow if '*' in (dom_field, dow_field) else dom or dow

    def matches(self, value: dt.datetime) -> bool:
        return (
            value.minute in self.minute
            and value.hour in self.hour
            and value.month in self.month
            and self._matches_day(value)
        )

    def matching_minutes(self, start: dt.datetime) -> Iterator[dt.datetime]:
        # Only visit selected months and real calendar days. Resolve DST after matching local fields.
        horizon = dt.timedelta(days=366 * 5)
        months, hours, minutes = sorted(self.month), sorted(self.hour), sorted(self.minute)
        for year in range(start.year, min(start.year + 6, dt.MAXYEAR) + 1):
            for month in months:
                if (year, month) < (start.year, start.month):
                    continue
                first_day = start.day if (year, month) == (start.year, start.month) else 1
                for day in range(first_day, calendar.monthrange(year, month)[1] + 1):
                    date = dt.date(year, month, day)
                    if not self._matches_day(date):
                        continue
                    for hour in hours:
                        if date == start.date() and hour < start.hour:
                            continue
                        for minute in minutes:
                            candidate = dt.datetime(year, month, day, hour, minute)
                            if candidate - start >= horizon:
                                return
                            if candidate >= start:
                                yield candidate

    def next_run(self, after: dt.datetime, *, timezone: str = 'UTC') -> dt.datetime | None:
        return ScheduleSpec(schedule_type='cron', cron_expression=self.expression, timezone=timezone).next_run(after)


def _is_valid_local(local: dt.datetime, zone: ZoneInfo, fold: int = 0) -> bool:
    aware = local.replace(tzinfo=zone, fold=fold)
    return aware.astimezone(dt.timezone.utc).astimezone(zone).replace(tzinfo=None) == local


def _resolve_local(local: dt.datetime, zone: ZoneInfo) -> tuple[dt.datetime, bool]:
    """Resolve a local minute, moving a DST gap to its first valid minute."""
    if _is_valid_local(local, zone, 0):
        return local.replace(tzinfo=zone, fold=0), False
    probe = local
    for _ in range(180):
        probe += dt.timedelta(minutes=1)
        if _is_valid_local(probe, zone, 0):
            return probe.replace(tzinfo=zone, fold=0), True
    raise ValueError(f'could not resolve local time {local!s} in {zone.key}')


def _jitter(task_uuid: str | None, jitter_seconds: int) -> int:
    if not task_uuid or jitter_seconds <= 0:
        return 0
    digest = hashlib.sha256(task_uuid.encode('utf-8')).digest()
    return int.from_bytes(digest[:8], 'big') % jitter_seconds


@dataclass(slots=True)
class ScheduleSpec:
    schedule_type: str
    cron_expression: str | None = None
    interval_seconds: int | None = None
    run_at: dt.datetime | None = None
    timezone: str = 'UTC'
    task_uuid: str | None = None
    jitter_seconds: int = 0
    remaining_runs: int | None = None
    misfire_policy: str = 'skip'
    misfire_grace_seconds: int = 60
    timeout_seconds: int = 300
    retry_policy: Mapping[str, Any] = field(default_factory=lambda: {'max_attempts': 0})
    timezone_rule_version: str = field(default_factory=lambda: getattr(sys, 'tzname', ('UTC',))[0] or 'UTC')
    last_calculation_warning: str | None = None
    _cron: CronExpression | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.schedule_type = self.schedule_type.lower()
        if self.schedule_type not in {'cron', 'interval', 'once'}:
            raise ValueError(f'unsupported schedule type: {self.schedule_type}')
        if self.schedule_type == 'cron':
            if not self.cron_expression:
                raise ValueError('cron_expression is required')
            self._cron = CronExpression.parse(self.cron_expression)
        elif self.schedule_type == 'interval':
            try:
                self.interval_seconds = int(self.interval_seconds) if self.interval_seconds is not None else None
            except (TypeError, ValueError) as exc:
                raise ValueError('interval_seconds must be an integer') from exc
            if self.interval_seconds is None or self.interval_seconds < 60:
                raise ValueError('interval_seconds must be at least 60')
        elif self.run_at is None:
            raise ValueError('run_at is required for once schedules')
        if self.timezone:
            try:
                ZoneInfo(self.timezone)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f'unknown timezone: {self.timezone}') from exc
        try:
            self.jitter_seconds = int(self.jitter_seconds)
            self.timeout_seconds = int(self.timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError('jitter_seconds and timeout_seconds must be integers') from exc
        if self.jitter_seconds < 0:
            raise ValueError('jitter_seconds must not be negative')
        if self.remaining_runs is not None and self.remaining_runs < 1:
            raise ValueError('remaining_runs must be positive or None')
        if self.misfire_policy not in {'skip', 'fire_once'}:
            raise ValueError('misfire_policy must be skip or fire_once')
        if not 10 <= self.timeout_seconds <= 3600:
            raise ValueError('timeout_seconds must be between 10 and 3600')
        self.retry_policy = dict(self.retry_policy or {})
        try:
            max_attempts = int(self.retry_policy.get('max_attempts', 0))
        except (TypeError, ValueError) as exc:
            raise ValueError('retry_policy.max_attempts must be an integer') from exc
        if not 0 <= max_attempts <= 3:
            raise ValueError('retry_policy.max_attempts must be between 0 and 3')

    @property
    def cron(self) -> CronExpression | None:
        return self._cron

    def next_task_run(
        self, owner_type: str | None, after: dt.datetime, *, now: dt.datetime | None = None
    ) -> dt.datetime | None:
        """Workflow interval projections count local minutes from midnight."""
        if (
            owner_type == 'workflow'
            and self.schedule_type == 'interval'
            and self.interval_seconds
            and self.interval_seconds <= 1440 * 60
            and self.interval_seconds % 60 == 0
        ):
            # On recovery, skip missed slots in local time instead of adding elapsed periods.
            if now is not None:
                after = max(_utc_naive(after), _utc_naive(now))
            return _utc_naive(next_every_slot(self.interval_seconds // 60, self.timezone, after))
        return self.next_run(after)

    def next_run(self, after: dt.datetime, *, warning_sink: list[str] | None = None) -> dt.datetime | None:
        after = _utc_naive(after)
        if self.schedule_type == 'once':
            due = _utc_naive(self.run_at)  # type: ignore[arg-type]
            return due if due > after else None
        if self.schedule_type == 'interval':
            return after + dt.timedelta(seconds=self.interval_seconds)  # type: ignore[arg-type]
        zone = ZoneInfo(self.timezone)
        # Search in unshifted UTC so a pending occurrence is not skipped when its cron minute has passed.
        jitter = dt.timedelta(seconds=_jitter(self.task_uuid, self.jitter_seconds))
        local_after = (after - jitter).replace(tzinfo=dt.timezone.utc).astimezone(zone)
        start = local_after.replace(tzinfo=None, second=0, microsecond=0) + dt.timedelta(minutes=1)
        assert self._cron is not None
        # As in classic cron, a wildcard minute or hour runs again in a repeated (fall-back) hour;
        # fixed times run only the first time.
        repeats = any(part.startswith('*') for part in _MULTISPACE.split(self._cron.expression)[:2])
        overlap = local_after.replace(fold=0).utcoffset() - local_after.replace(fold=1).utcoffset()
        if repeats and overlap > dt.timedelta(0):
            # The second pass revisits wall times earlier than local_after.
            start -= overlap
        repeated_due: dt.datetime | None = None
        for candidate in self._cron.matching_minutes(start):
            aware, shifted = _resolve_local(candidate, zone)
            if shifted:
                message = f'DST gap shifted {candidate.isoformat()} in {self.timezone}'
                self.last_calculation_warning = message
                if warning_sink is not None:
                    warning_sink.append(message)
            due = aware.astimezone(dt.timezone.utc).replace(tzinfo=None)
            due += jitter
            if repeats and not shifted and repeated_due is None:
                second = (
                    candidate.replace(tzinfo=zone, fold=1).astimezone(dt.timezone.utc).replace(tzinfo=None) + jitter
                )
                if second > due and second > after:
                    repeated_due = second
            if due > after:
                # A later wall time's first pass can follow an earlier wall time's second pass.
                return due if repeated_due is None else min(due, repeated_due)
        raise ValueError('could not find a matching cron occurrence within search horizon')

    calculate_next_run = next_run

    def preview_next_runs(self, count: int = 3, *, now: dt.datetime | None = None) -> list[dt.datetime]:
        return preview_next_runs(self, count, now=now)


def parse_schedule(spec: ScheduleSpec | Mapping[str, Any] | str, **kwargs: Any) -> ScheduleSpec:
    """Build and validate a :class:`ScheduleSpec` from a mapping or fields."""
    if isinstance(spec, ScheduleSpec):
        return spec
    validation_now = kwargs.pop('now', None)
    if isinstance(spec, str):
        values: dict[str, Any] = {'schedule_type': spec}
        values.update(kwargs)
    else:
        values = dict(spec)
        values.update(kwargs)
    if 'type' in values and 'schedule_type' not in values:
        values['schedule_type'] = values.pop('type')
    if 'cron' in values and 'cron_expression' not in values:
        values['cron_expression'] = values.pop('cron')
    result = ScheduleSpec(**values)
    if result.schedule_type == 'once' and validation_now is not None:
        run_at = _utc_naive(result.run_at)  # type: ignore[arg-type]
        if run_at <= _utc_naive(validation_now):
            raise ValueError('once run_at must be in the future')
    return result


def next_run(spec: ScheduleSpec | Mapping[str, Any], after: dt.datetime) -> dt.datetime | None:
    return parse_schedule(spec).next_run(after)


def preview_next_runs(
    spec: ScheduleSpec | Mapping[str, Any], count: int = 3, *, now: dt.datetime | None = None
) -> list[dt.datetime]:
    if count < 0:
        raise ValueError('count must not be negative')
    schedule = parse_schedule(spec)
    cursor = _utc_naive(now or dt.datetime.now(dt.timezone.utc))
    result: list[dt.datetime] = []
    for _ in range(count):
        due = schedule.next_run(cursor)
        if due is None:
            break
        result.append(due)
        cursor = due
    return result


def apply_misfire(
    spec: ScheduleSpec,
    due: dt.datetime,
    now: dt.datetime,
) -> tuple[str, dt.datetime | None]:
    """Return ``(decision, next_due)`` for a due occurrence.

    ``decision`` is ``fire``, ``fire_once`` or ``skip``.  The helper is pure so
    repositories can apply the result in their own transaction.
    """
    due = _utc_naive(due)
    now = _utc_naive(now)
    late = (now - due).total_seconds()
    if late <= spec.misfire_grace_seconds:
        return 'fire', None
    if spec.misfire_policy == 'fire_once':
        return 'fire_once', None
    return 'skip', None


validate_schedule = parse_schedule
parse = parse_schedule
compute_next_run = next_run
parse_cron = CronExpression.parse
CronParser = CronExpression


class ScheduleParser:
    """Class-shaped facade retained for parser-oriented integrations."""

    @staticmethod
    def parse(spec: ScheduleSpec | Mapping[str, Any] | str, **kwargs: Any) -> ScheduleSpec:
        return parse_schedule(spec, **kwargs)

    @staticmethod
    def next_run(spec: ScheduleSpec | Mapping[str, Any], after: dt.datetime) -> dt.datetime | None:
        return next_run(spec, after)

    @staticmethod
    def preview_next_runs(
        spec: ScheduleSpec | Mapping[str, Any], count: int = 3, *, now: dt.datetime | None = None
    ) -> list[dt.datetime]:
        return preview_next_runs(spec, count, now=now)
