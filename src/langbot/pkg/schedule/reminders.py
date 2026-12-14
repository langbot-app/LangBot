"""Rules for reminders set inside a chat: when they run and how often they may."""

from __future__ import annotations

import datetime as dt
import re
import typing
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .parser import parse_schedule

MAX_PER_CONVERSATION = 20
MAX_PER_WORKSPACE = 1000
MIN_REPEAT_SECONDS = 5 * 60
MAX_AHEAD = dt.timedelta(days=366)
MAX_CHAIN_DEPTH = 3
DEFAULT_QUIET_HOURS = ('23:00', '07:00')

_DURATION = re.compile(
    r'^P(?:(?P<days>\d{1,5})D)?'
    r'(?:T(?=\d)(?:(?P<hours>\d{1,6})H)?(?:(?P<minutes>\d{1,7})M)?(?:(?P<seconds>\d{1,8})S)?)?$'
)


def zone_of(name: str | None) -> dt.tzinfo:
    try:
        return ZoneInfo(name or 'UTC')
    except (ValueError, ZoneInfoNotFoundError):
        return dt.timezone.utc


def parse_duration(value: str) -> dt.timedelta:
    """An ISO 8601 duration of days, hours, minutes and seconds (``PT5M``, ``P1DT2H``)."""
    match = _DURATION.match(str(value or '').strip().upper())
    parts = {key: int(number) for key, number in (match.groupdict() if match else {}).items() if number}
    if not parts:
        raise ValueError('after must be an ISO 8601 duration such as PT5M or P1DT2H')
    return dt.timedelta(**parts)


def parse_instant(value: str, timezone_name: str) -> dt.datetime:
    """An ISO date-time; without an offset it is a wall time in ``timezone_name``."""
    try:
        moment = dt.datetime.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise ValueError('Times must be ISO 8601 date-times such as 2026-12-02T07:00') from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone_of(timezone_name))
    return moment.astimezone(dt.timezone.utc)


def reminder_schedule(
    *,
    at: str | None,
    after: str | None,
    every_minutes: int | None,
    cron: str | None,
    timezone_name: str,
    now: dt.datetime,
) -> dict[str, typing.Any]:
    """The schedule fields for exactly one way of saying when."""
    if sum(value is not None for value in (at, after, every_minutes, cron)) != 1:
        raise ValueError('Give exactly one of at, after, every_minutes or cron')
    if zone_of(timezone_name) is dt.timezone.utc and timezone_name != 'UTC':
        raise ValueError(f'Unknown time zone {timezone_name!r}')
    if at is not None or after is not None:
        moment = parse_instant(at, timezone_name) if at is not None else now + parse_duration(after or '')
        if moment <= now:
            raise ValueError('The reminder time has already passed')
        if moment - now > MAX_AHEAD:
            raise ValueError('Reminders can be set at most one year ahead')
        return {'schedule_type': 'once', 'run_at': moment, 'timezone': timezone_name}
    if every_minutes is not None:
        if every_minutes * 60 < MIN_REPEAT_SECONDS:
            raise ValueError(f'Repeating reminders must be at least {MIN_REPEAT_SECONDS // 60} minutes apart')
        return {'schedule_type': 'interval', 'interval_seconds': every_minutes * 60, 'timezone': timezone_name}
    fields = {'schedule_type': 'cron', 'cron_expression': str(cron).strip(), 'timezone': timezone_name}
    spec = parse_schedule(fields, now=now)
    previous = None
    moment: dt.datetime = now
    horizon = now.astimezone(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=8)
    # Every weekly pattern shows up within eight days; three runs cover sparser ones.
    for count in range(8 * 24 * 3600 // MIN_REPEAT_SECONDS + 8):
        try:
            following = spec.next_run(moment)
        except ValueError:
            break
        if following is None or (count >= 3 and following > horizon):
            break
        if previous is not None and (following - previous).total_seconds() < MIN_REPEAT_SECONDS:
            raise ValueError(f'Repeating reminders must be at least {MIN_REPEAT_SECONDS // 60} minutes apart')
        previous = moment = following
    if previous is None:
        raise ValueError('This cron expression never runs')
    return fields


def parse_quiet_hours(value: str | None) -> tuple[str, str] | None:
    """Stored ``HH:MM-HH:MM``; ``off`` disables; unset or invalid means the default."""
    text = (value or '').strip()
    if text == 'off':
        return None
    match = re.match(r'^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$', text)
    return (text[:5], text[6:]) if match else DEFAULT_QUIET_HOURS


def in_quiet_hours(hours: tuple[str, str] | None, timezone_name: str, now: dt.datetime | None = None) -> bool:
    if hours is None:
        return False
    local = (now or dt.datetime.now(dt.timezone.utc)).astimezone(zone_of(timezone_name)).strftime('%H:%M')
    start, end = hours
    return start <= local < end if start <= end else local >= start or local < end
