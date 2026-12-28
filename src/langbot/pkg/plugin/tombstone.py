import asyncio
import datetime
import json
import uuid
from urllib.parse import urlencode

import sqlalchemy as sa

from ..cloud.idle_notice import send_idle_notice
from ..entity.persistence.mcp import MCPServer
from ..entity.persistence.operation_log import WorkspaceOperationLog
from ..entity.persistence.plugin import PluginSetting as Setting
from ..entity.persistence.workspace import Workspace
from ..persistence.plugin_idle import (
    NOTICE,
    RESTORED,
    RESTORING_PREFIX,
    active_at,
    claim_email,
    queue_email,
    release_email,
    release_restore_guard,
    sweep_blocked,
    update_restore_guard,
)
from ..workspace.errors import ExtensionLimitReachedError
from ..persistence.workspace_metadata import (
    delete_workspace_metadata,
    get_workspace_metadata,
    upsert_workspace_metadata,
)


SWEEP_INTERVAL_SECONDS = 3600
RESTORE_RENEW_SECONDS = SWEEP_INTERVAL_SECONDS / 3

# Process-lifetime aggregates for the Cloud runtime ops channel. They carry no
# Workspace or plugin identifiers.
_STATS: dict = {
    'sweeps': 0,
    'tombstoned_total': 0,
    'restores': 0,
    'restored_installations': 0,
    'restore_rejected': 0,
    'restore_failures': 0,
    'last_restore_at': None,
    'last_sweep': None,
}


def options(ap):
    return ap.instance_config.data.get('plugin', {}).get('tombstone', {})


def _utc_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat().replace('+00:00', 'Z')


def stats_snapshot(ap) -> dict:
    """Configuration and aggregate sweep/restore results since Core started."""

    config = options(ap)
    return {
        'enabled': bool(config.get('enabled')),
        'dry_run': bool(config.get('dry_run', True)),
        'idle_days': config.get('idle_days', 3),
        'idle_days_source': 'entitlement' if getattr(ap.deployment, 'mode', None) == 'cloud' else 'config',
        'sweep_interval_seconds': SWEEP_INTERVAL_SECONDS,
        **{key: (dict(value) if isinstance(value, dict) else value) for key, value in _STATS.items()},
    }


async def tombstoned_count(ap, scope) -> int:
    async with ap.persistence_mgr.tenant_uow(scope) as uow:
        return (
            await uow.execute(
                sa.select(sa.func.count())
                .select_from(Setting)
                .where(Setting.workspace_uuid == scope, Setting.tombstoned_at.is_not(None))
            )
        ).scalar_one()


async def _sweep_and_count(ap, binding, *, dry_run):
    execution = ap.plugin_connector._execution_from_binding(binding)
    swept = await sweep_one(ap, execution, dry_run=dry_run)
    current = await tombstoned_count(ap, execution.workspace_uuid)
    if current and not dry_run:
        await _deliver_email(ap, execution.workspace_uuid, current)
    return swept, current


async def _deliver_email(ap, scope, plugins):
    """Send the queued owner email. A failure waits for the next sweep and never fails this one."""
    if getattr(ap.deployment, 'mode', None) != 'cloud':
        return
    try:
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        async with ap.persistence_mgr.tenant_uow(scope) as uow:
            queued_at = await claim_email(uow, scope, now=now)
        if not queued_at:
            return
        status = 'failed'
        try:
            current = (await info(ap, scope))['policy']
            # No policy means the Workspace was upgraded since the sweep.
            status = (
                'skipped'
                if current is None
                else await send_idle_notice(
                    ap, scope, plugins=plugins, days=current['idle_tombstone_days'], upgrade_url=current['upgrade_url']
                )
            )
        finally:
            if status == 'failed':
                async with ap.persistence_mgr.tenant_uow(scope) as uow:
                    await release_email(uow, scope, queued_at)
    except Exception as exc:
        ap.logger.warning('Idle Workspace email for %s failed: %s', scope, exc)


async def workspace_entitlement(ap, scope):
    if getattr(ap.deployment, 'mode', None) != 'cloud':
        return None
    return await ap.entitlement_resolver.resolve(scope)


async def policy(ap, scope, workspace, uow):
    if not options(ap).get('enabled'):
        return None
    snapshot = await workspace_entitlement(ap, scope)
    days = snapshot.limits.get('plugins.idle_tombstone_days', 0) if snapshot else options(ap).get('idle_days', 3)
    if days <= 0:
        return None
    inbound = await active_at(uow, scope)
    restored = await get_workspace_metadata(uow, scope, RESTORED)
    active = max(filter(None, (inbound, datetime.datetime.fromisoformat(restored) if restored else None)), default=None)
    if active is None:
        installed = (
            await uow.execute(sa.select(sa.func.min(Setting.created_at)).where(Setting.workspace_uuid == scope))
        ).scalar()
        active = max(filter(None, (installed, workspace.plugin_activity_observed_since, workspace.created_at)))
    return days, active, active + datetime.timedelta(days=days)


async def workspace_row(uow, scope, *, lock=True):
    query = sa.select(Workspace).where(Workspace.uuid == scope)
    if lock:
        await active_at(uow, scope, lock=True)
    return (await uow.session.scalars(query)).one()


async def info(ap, scope, *, dismiss=False):
    async with ap.persistence_mgr.tenant_uow(scope) as uow:
        workspace = await workspace_row(uow, scope, lock=dismiss)
        if dismiss:
            await delete_workspace_metadata(uow, scope, [NOTICE])
        current = await policy(ap, scope, workspace, uow)
        notice = await get_workspace_metadata(uow, scope, NOTICE)
    result = {'policy': None, 'notice_at': notice}
    if current:
        days, active, eligible = current
        space = ap.instance_config.data.get('space', {}).get('url', 'https://space.langbot.app').rstrip('/')
        query = urlencode({'environment': 'new', 'step': 'subscription', 'workspace': scope})
        result['policy'] = {
            'idle_tombstone_days': days,
            'last_active_at': active.isoformat() + 'Z',
            'tombstone_eligible_at': eligible.isoformat() + 'Z',
            'upgrade_url': f'{space}/cloud?{query}' if ap.deployment.mode == 'cloud' else None,
        }
    return result


async def sweep_one(ap, execution, *, dry_run):
    scope = execution.workspace_uuid
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    async with ap.persistence_mgr.tenant_uow(scope) as uow:
        await ap.plugin_connector.validate_workspace_context(execution)
        workspace = await workspace_row(uow, scope, lock=not dry_run)
        current = await policy(ap, scope, workspace, uow)
        if not current or current[2] > now:
            return 0
        if dry_run:
            if await sweep_blocked(uow, scope, last_active=current[1], now=now, dry_run=True):
                return 0
            return (
                await uow.execute(
                    sa.select(sa.func.count())
                    .select_from(Setting)
                    .where(Setting.workspace_uuid == scope, Setting.tombstoned_at.is_(None))
                )
            ).scalar_one()
        rows = (
            await uow.session.scalars(
                sa.select(Setting)
                .where(Setting.workspace_uuid == scope, Setting.tombstoned_at.is_(None))
                .order_by(Setting.plugin_author, Setting.plugin_name)
                .with_for_update()
            )
        ).all()
        if not rows or await sweep_blocked(uow, scope, last_active=current[1], now=now, dry_run=False):
            return 0
        for row in rows:
            row.tombstoned_at, row.tombstone_reason, row.tombstone_idle_days = now, 'workspace_idle', current[0]
            row.runtime_revision += 1
        await upsert_workspace_metadata(uow, scope, NOTICE, now.isoformat() + 'Z')
        if getattr(ap.deployment, 'mode', None) == 'cloud':
            await queue_email(uow, scope, last_active=current[1], now=now)
        previous = (
            await uow.execute(
                sa.select(WorkspaceOperationLog.record_hash)
                .where(WorkspaceOperationLog.workspace_uuid == scope)
                .order_by(WorkspaceOperationLog.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        fields = dict(
            workspace_uuid=scope,
            principal_type='system',
            action='tombstone',
            resource_type='plugin',
            level=1,
            outcome='ok',
            prev_hash=previous,
            detail=json.dumps({'plugins': [f'{row.plugin_author}/{row.plugin_name}' for row in rows]}),
        )
        uow.session.add(WorkspaceOperationLog(**fields, record_hash=ap.workspace_settings_service.record_hash(fields)))
    await ap.plugin_connector._synchronize_workspace(execution)
    return len(rows)


async def sweep_loop(ap):
    while True:
        try:
            started = datetime.datetime.now(datetime.UTC)
            bindings = await ap.workspace_service.list_active_execution_bindings()
            dry_run = options(ap).get('dry_run', True)
            workspaces = installations = failures = 0
            tombstoned_now = workspaces_with_tombstones = 0
            for start in range(0, len(bindings), 4):
                results = await asyncio.gather(
                    *(_sweep_and_count(ap, binding, dry_run=dry_run) for binding in bindings[start : start + 4]),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, Exception):
                        failures += 1
                        ap.logger.warning('Plugin tombstone workspace scan failed: %s', result)
                        continue
                    swept, current = result
                    if swept:
                        workspaces += 1
                        installations += swept
                    if current:
                        workspaces_with_tombstones += 1
                        tombstoned_now += current
            ap.logger.info(
                'Plugin tombstone dry_run=%s workspaces=%d installations=%d failures=%d',
                dry_run,
                workspaces,
                installations,
                failures,
            )
            _STATS['sweeps'] += 1
            if not dry_run:
                _STATS['tombstoned_total'] += installations
            _STATS['last_sweep'] = {
                'started_at': started.isoformat().replace('+00:00', 'Z'),
                'duration_ms': round((datetime.datetime.now(datetime.UTC) - started).total_seconds() * 1000),
                'dry_run': bool(dry_run),
                'workspaces_scanned': len(bindings),
                'workspaces_hit': workspaces,
                'installations': installations,
                'failures': failures,
                'tombstoned_installations': tombstoned_now,
                'workspaces_with_tombstones': workspaces_with_tombstones,
            }
        except Exception:
            ap.logger.exception('Plugin tombstone scan failed')
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


async def restore(ap, execution, target=None):
    try:
        restored = await _restore(ap, execution, target)
    except ValueError:
        _STATS['restore_rejected'] += 1
        raise
    except Exception:
        _STATS['restore_failures'] += 1
        raise
    if restored:
        _STATS['restores'] += 1
        _STATS['restored_installations'] += restored
        _STATS['last_restore_at'] = _utc_iso()


def _guard_expiry():
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(seconds=SWEEP_INTERVAL_SECONDS)


async def _renew_guard(ap, scope, guard, done):
    # Runtime may apply several slow installations serially. Do not keep a
    # database transaction open while waiting for a worker or a renewal tick.
    while not done.is_set():
        try:
            async with asyncio.timeout(RESTORE_RENEW_SECONDS):
                await done.wait()
        except TimeoutError:
            async with ap.persistence_mgr.tenant_uow(scope) as uow:
                await update_restore_guard(uow, scope, guard, expires=_guard_expiry())


async def _restore(ap, execution, target=None):
    scope = execution.workspace_uuid
    snapshot = await workspace_entitlement(ap, scope)
    limit = (
        snapshot.limit('plugins.max')
        if snapshot
        else ap.instance_config.data.get('system', {}).get('limitation', {}).get('max_extensions', -1)
    )
    async with ap.persistence_mgr.tenant_uow(scope) as uow:
        await workspace_row(uow, scope)
        rows = (
            await uow.session.scalars(
                sa.select(Setting)
                .where(Setting.workspace_uuid == scope)
                .order_by(Setting.plugin_author, Setting.plugin_name)
                .with_for_update()
            )
        ).all()
        selected = [
            row
            for row in rows
            if row.tombstoned_at and (target is None or target == (row.plugin_author, row.plugin_name))
        ]
        if target and not selected:
            raise ValueError('Plugin is not tombstoned in this workspace')
        servers = (
            await uow.execute(
                sa.select(sa.func.count()).select_from(MCPServer).where(MCPServer.workspace_uuid == scope)
            )
        ).scalar_one()
        if limit >= 0 and sum(row.tombstoned_at is None for row in rows) + len(selected) + servers > limit:
            raise ExtensionLimitReachedError(f'Maximum number of extensions ({limit}) reached')
        restoring = [
            (
                row.installation_uuid,
                row.runtime_revision + 1,
                row.plugin_author,
                row.plugin_name,
                row.enabled,
                row.tombstoned_at,
                row.tombstone_reason,
                row.tombstone_idle_days,
            )
            for row in selected
        ]
        for row in selected:
            row.tombstoned_at = row.tombstone_reason = row.tombstone_idle_days = None
            row.runtime_revision += 1
        if not restoring:
            return 0
        # Publish the guard with the installations. A sweep may run while
        # Runtime starts them, before a successful restore resets the clock.
        # Independent keys protect overlapping restores; a crashed Core can
        # defer cleanup for at most one sweep interval.
        guard = RESTORING_PREFIX + uuid.uuid4().hex
        await upsert_workspace_metadata(uow, scope, guard, _guard_expiry().isoformat())
        if not any(row.tombstoned_at for row in rows):
            await delete_workspace_metadata(uow, scope, [NOTICE])
    try:
        done = asyncio.Event()
        renewal = asyncio.create_task(_renew_guard(ap, scope, guard, done))
        try:
            await ap.plugin_connector._synchronize_workspace(execution)
            for _, _, author, name, enabled, *_ in restoring:
                if enabled:
                    await ap.plugin_connector._wait_for_installed_plugin_ready(author, name, None)
        finally:
            done.set()
            # Join an in-flight write without masking the original Runtime failure.
            await asyncio.gather(renewal, return_exceptions=True)
        renewal.result()
        async with ap.persistence_mgr.tenant_uow(scope) as uow:
            if not await release_restore_guard(uow, scope, guard):
                raise RuntimeError('Plugin restore guard was lost during startup')
            await upsert_workspace_metadata(
                uow, scope, RESTORED, datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat()
            )
    except (Exception, asyncio.CancelledError) as exc:
        async with ap.persistence_mgr.tenant_uow(scope) as uow:
            await workspace_row(uow, scope)
            # Match the sweep's installation-before-guard lock order. A close
            # error can follow a successful commit, or a sweep can reclaim a
            # stalled restore. Neither outcome is ours to undo.
            await uow.execute(
                sa.select(Setting.installation_uuid)
                .where(Setting.workspace_uuid == scope, Setting.installation_uuid.in_([row[0] for row in restoring]))
                .order_by(Setting.plugin_author, Setting.plugin_name)
                .with_for_update()
            )
            if not await release_restore_guard(uow, scope, guard):
                raise
            for installation, revision, _, _, _, timestamp, reason, days in restoring:
                result = await uow.execute(
                    sa.update(Setting)
                    .where(
                        Setting.workspace_uuid == scope,
                        Setting.installation_uuid == installation,
                        Setting.runtime_revision == revision,
                        Setting.tombstoned_at.is_(None),
                    )
                    .values(
                        tombstoned_at=timestamp,
                        tombstone_reason=reason,
                        tombstone_idle_days=days,
                        runtime_revision=revision + 1,
                    )
                )
                if result.rowcount:
                    await upsert_workspace_metadata(uow, scope, NOTICE, timestamp.isoformat() + 'Z')
        try:
            await ap.plugin_connector._synchronize_workspace(execution)
        except Exception as cleanup_error:
            exc.add_note(f'Plugin restore rollback reconciliation failed: {cleanup_error!r}')
        raise
    return len(restoring)
