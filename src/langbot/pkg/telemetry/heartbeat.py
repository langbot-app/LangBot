"""Instance heartbeat telemetry.

Sends a periodic (startup + daily) anonymous snapshot of the instance's
configuration profile so feature *adoption* can be measured separately from
feature *usage* (which is covered by per-query telemetry).

The snapshot contains only configuration categories and object counts —
never names of user resources (except adapter type names, which are LangBot
adapter identifiers, not account info), never message content, never
credentials.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from ..utils import constants, platform as platform_utils
from . import usage


HEARTBEAT_INTERVAL_SECONDS = 24 * 3600


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    """One anonymous resource summary. Never pass registries or user content here."""

    workspace_uuid: str
    created_at: datetime | None
    features: dict


class HeartbeatSource(Protocol):
    """Core supplies fresh snapshots after all runtime registries are available."""

    @property
    def cloud_runtime(self) -> bool: ...

    def enabled(self) -> bool: ...

    async def snapshots(self) -> list[WorkspaceSnapshot]: ...


def _message_policy_counts(bots):
    from ..message_policy import schema
    from ..command.catalog import DESCRIPTIONS
    from ..command.permissions import builtin_settings

    counts = dict.fromkeys(
        (
            'non_neutral_policy_bots',
            'commands_disabled_bots',
            'custom_prefix_bots',
            'builtin_disabled_bots',
            'silent_denial_bots',
            'all_plugins_bots',
            'route_policy_overrides',
        ),
        0,
    )
    neutral = schema.neutral_policy()
    for bot in bots:
        entity = getattr(bot, 'bot_entity', bot)
        policy = schema.resolve_policy(getattr(entity, 'message_policy', None))
        settings = getattr(entity, 'command_settings', None) or {}
        counts['non_neutral_policy_bots'] += policy != neutral
        counts['commands_disabled_bots'] += not settings.get('enabled', True)
        counts['custom_prefix_bots'] += settings.get('prefixes', ['/']) != ['/']
        # Only a built-in that is on by default and turned off counts: /model is
        # off by default, so "any disabled" would count every bot.
        counts['builtin_disabled_bots'] += any(
            builtin_settings({}, name)['enabled'] and not builtin_settings(settings, name)['enabled']
            for name in DESCRIPTIONS
        )
        counts['silent_denial_bots'] += settings.get('denied_reply', 'silent') == 'silent'
        counts['all_plugins_bots'] += schema.enabled_plugins(policy) is None
        counts['route_policy_overrides'] += sum(
            bool(route.get('policy')) for route in getattr(entity, 'event_bindings', None) or []
        )
    return counts


def _bot_processor_counts(bots) -> tuple[int, int]:
    """Count plugin-processor subscriptions and event bindings across bots."""
    processors = 0
    bindings = 0
    for bot in bots:
        entity = getattr(bot, 'bot_entity', bot)
        declared_processors = getattr(entity, 'plugin_processors', None)
        if isinstance(declared_processors, list):
            processors += len(declared_processors)
        declared_bindings = getattr(entity, 'event_bindings', None)
        if isinstance(declared_bindings, list):
            bindings += len(declared_bindings)
    return processors, bindings


def bot_features(bots) -> dict:
    """Summarize one Workspace's bots without retaining any runtime objects."""
    processors, bindings = _bot_processor_counts(bots)
    return {
        **_message_policy_counts(bots),
        'bot_count': len(bots),
        'adapters': sorted(
            {bot.adapter.__class__.__name__ for bot in bots if getattr(bot, 'enable', False) and bot.adapter}
        ),
        'plugin_processor_count': processors,
        'event_binding_count': bindings,
    }


def build_heartbeat_payload(snapshot: WorkspaceSnapshot, *, enabled: bool) -> dict:
    """Serialize one Workspace's resource summary and its pending usage."""
    workspace_uuid = snapshot.workspace_uuid
    features = {'deploy_platform': platform_utils.get_platform(), **snapshot.features}
    for field, pattern in (('deploy_source', r'[a-z0-9_-]{1,32}'), ('deploy_tool_version', r'[0-9A-Za-z.+_-]{1,32}')):
        value = os.environ.get(f'LANGBOT_{field.upper()}', '')
        if re.fullmatch(pattern, value):
            features[field] = value
    batch = usage.take_batch(workspace_uuid) if enabled else None
    features['lbctl_versions'] = (
        sorted({dims['version'] for metric, dims, _count in batch['c'] if metric == 'lbctl.client'})[:5]
        if batch
        else []
    )
    if batch:
        features['usage'] = batch

    return {
        'event_type': 'instance_heartbeat',
        'query_id': '',
        'version': constants.semantic_version,
        'instance_id': constants.instance_id,
        'workspace_uuid': workspace_uuid,
        'workspace_create_ts': _workspace_created_timestamp(snapshot.created_at),
        'instance_create_ts': constants.instance_create_ts,
        'edition': constants.edition,
        'features': features,
        'timestamp': datetime.now(timezone.utc).isoformat(),
    }


def _workspace_created_timestamp(created_at: datetime | None) -> int:
    if created_at is None:
        return 0
    if created_at.tzinfo is None:
        # SQLAlchemy may return persisted UTC values without tzinfo. Never
        # reinterpret them in the host's local timezone.
        created_at = created_at.replace(tzinfo=timezone.utc)
    return int(created_at.timestamp())


async def build_heartbeat_payloads(source: HeartbeatSource) -> list[dict]:
    return [build_heartbeat_payload(snapshot, enabled=source.enabled()) for snapshot in await source.snapshots()]


async def heartbeat_loop(
    source: HeartbeatSource, *, send: Callable[[dict], Awaitable[bool | None]], logger: logging.Logger
) -> None:
    """Send one heartbeat shortly after startup, then daily."""
    # Small delay so managers (platform, skills, plugins) finish loading first
    await asyncio.sleep(30)
    while True:
        try:
            for payload in await build_heartbeat_payloads(source):
                # Heartbeats are a daily bounded batch, not best-effort query events.
                # Await each send so the TelemetryManager's 8-task queue cannot drop
                # Workspaces after the first batch.
                # Sending every Workspace of a Cloud instance takes most of an hour, so
                # take the counters again right before sending: what happened since the
                # payloads were built goes out now, not a whole pass later.
                batch = usage.take_batch(payload['workspace_uuid']) if source.enabled() else None
                if batch:
                    payload['features']['usage'] = batch
                else:
                    payload['features'].pop('usage', None)
                try:
                    sent = await send(payload)
                except Exception:
                    usage.nack(payload['workspace_uuid'], batch)
                    raise
                if sent is True:
                    usage.ack(payload['workspace_uuid'], batch)
                else:
                    usage.nack(payload['workspace_uuid'], batch)
        except Exception as e:
            try:
                logger.debug(f'Telemetry heartbeat failed: {e}')
            except Exception:
                pass
        # Cloud dashboards need fresh scoped snapshots, including Workspaces
        # discovered after startup. A transient startup/projection failure must
        # not suppress synchronization for an entire day.
        await asyncio.sleep(heartbeat_interval(source.cloud_runtime))


def heartbeat_interval(cloud_runtime: bool) -> int:
    try:
        return max(30, int(os.environ['LANGBOT_TELEMETRY_HEARTBEAT_SECONDS']))
    except (KeyError, ValueError):
        return 300 if cloud_runtime else HEARTBEAT_INTERVAL_SECONDS
