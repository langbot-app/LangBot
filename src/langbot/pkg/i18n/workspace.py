"""Workspace-owned message language and time zone, stored in the existing tenant metadata."""

from __future__ import annotations

import time
from collections import OrderedDict

from ..persistence.workspace_metadata import (
    get_workspace_metadata,
    insert_workspace_metadata_if_absent,
    upsert_workspace_metadata,
)
from . import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, normalize_language

LANGUAGE_KEY = 'message_language'
_CACHE_TTL = 30
_CACHE_SIZE = 256


def _cache(ap) -> OrderedDict:
    cache = getattr(ap, '_message_language_cache', None)
    if cache is None:
        cache = OrderedDict()
        ap._message_language_cache = cache
    return cache


async def get_workspace_language(ap, workspace_uuid: str, *, refresh: bool = False) -> str:
    if not workspace_uuid:
        return DEFAULT_LANGUAGE
    cache = _cache(ap)
    cached = cache.get(workspace_uuid)
    if not refresh and cached and cached[1] > time.monotonic():
        return cached[0]
    manager = getattr(ap, 'persistence_mgr', None)
    if manager is None or not callable(getattr(manager, 'tenant_uow', None)):
        return DEFAULT_LANGUAGE
    async with manager.tenant_uow(workspace_uuid) as uow:
        locale = normalize_language(await get_workspace_metadata(uow, workspace_uuid, LANGUAGE_KEY))
    cache[workspace_uuid] = (locale, time.monotonic() + _CACHE_TTL)
    cache.move_to_end(workspace_uuid)
    while len(cache) > _CACHE_SIZE:
        cache.popitem(last=False)
    return locale


async def set_workspace_language(ap, workspace_uuid: str, locale: str) -> str:
    if locale not in SUPPORTED_LANGUAGES:
        raise ValueError('Unsupported Workspace language')
    async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
        await upsert_workspace_metadata(uow, workspace_uuid, LANGUAGE_KEY, locale, target=ap.persistence_mgr)
    # Synchronous platform callbacks may run in SDK threads. Publish the new
    # value only after commit, so they see changes without restarting a bot.
    _cache(ap)[workspace_uuid] = (locale, time.monotonic() + _CACHE_TTL)
    while len(_cache(ap)) > _CACHE_SIZE:
        _cache(ap).popitem(last=False)
    return locale


TIMEZONE_KEY = 'timezone'
DEFAULT_TIMEZONE = 'UTC'


def normalize_timezone(value) -> str | None:
    """An IANA time zone name this runtime knows, else None."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    try:
        ZoneInfo(value.strip())
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return value.strip()


def _timezone_cache(ap) -> OrderedDict:
    cache = getattr(ap, '_workspace_timezone_cache', None)
    if cache is None:
        cache = OrderedDict()
        ap._workspace_timezone_cache = cache
    return cache


def _remember_timezone(ap, workspace_uuid: str, value: str | None) -> None:
    cache = _timezone_cache(ap)
    cache[workspace_uuid] = (value, time.monotonic() + _CACHE_TTL)
    cache.move_to_end(workspace_uuid)
    while len(cache) > _CACHE_SIZE:
        cache.popitem(last=False)


async def get_workspace_timezone_setting(ap, workspace_uuid: str, *, refresh: bool = False) -> str | None:
    """The configured Workspace time zone, or None when it was never set."""
    if not workspace_uuid:
        return None
    cached = _timezone_cache(ap).get(workspace_uuid)
    if not refresh and cached and cached[1] > time.monotonic():
        return cached[0]
    manager = getattr(ap, 'persistence_mgr', None)
    if manager is None or not callable(getattr(manager, 'tenant_uow', None)):
        return None
    async with manager.tenant_uow(workspace_uuid) as uow:
        value = normalize_timezone(await get_workspace_metadata(uow, workspace_uuid, TIMEZONE_KEY))
    _remember_timezone(ap, workspace_uuid, value)
    return value


async def get_workspace_timezone(ap, workspace_uuid: str, *, refresh: bool = False) -> str:
    """The Workspace time zone used for schedules and time shown to Agents (UTC when unset)."""
    return await get_workspace_timezone_setting(ap, workspace_uuid, refresh=refresh) or DEFAULT_TIMEZONE


async def set_workspace_timezone(ap, workspace_uuid: str, value: str) -> str:
    timezone_name = normalize_timezone(value)
    if timezone_name is None:
        raise ValueError('Unknown time zone')
    async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
        await upsert_workspace_metadata(uow, workspace_uuid, TIMEZONE_KEY, timezone_name, target=ap.persistence_mgr)
    _remember_timezone(ap, workspace_uuid, timezone_name)
    return timezone_name


async def initialize_workspace_locale(ap, workspace_uuid: str, locale: str, timezone: str | None = None) -> None:
    """Seed a newly owned Workspace after bootstrap commits, without replacing manual settings."""
    zone = normalize_timezone(timezone)
    async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
        await insert_workspace_metadata_if_absent(uow, workspace_uuid, LANGUAGE_KEY, normalize_language(locale))
        if zone:
            await insert_workspace_metadata_if_absent(uow, workspace_uuid, TIMEZONE_KEY, zone)
    await get_workspace_language(ap, workspace_uuid, refresh=True)
    if zone:
        await get_workspace_timezone_setting(ap, workspace_uuid, refresh=True)


QUIET_HOURS_KEY = 'reminder_quiet_hours'


async def get_workspace_quiet_hours(ap, workspace_uuid: str) -> str | None:
    """The stored ``HH:MM-HH:MM`` (or ``off``) setting; None when never set."""
    manager = getattr(ap, 'persistence_mgr', None)
    if manager is None or not callable(getattr(manager, 'tenant_uow', None)):
        return None
    async with manager.tenant_uow(workspace_uuid) as uow:
        return await get_workspace_metadata(uow, workspace_uuid, QUIET_HOURS_KEY)
