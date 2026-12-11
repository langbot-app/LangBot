import asyncio
import datetime
import json
from urllib.parse import urlencode

import sqlalchemy as sa

from ..entity.persistence.mcp import MCPServer
from ..entity.persistence.operation_log import WorkspaceOperationLog
from ..entity.persistence.plugin import PluginSetting as Setting
from ..entity.persistence.workspace import Workspace
from ..persistence.plugin_idle import NOTICE, RESTORED, active_at
from ..persistence.workspace_metadata import (
    delete_workspace_metadata,
    get_workspace_metadata,
    upsert_workspace_metadata,
)


def options(ap):
    return ap.instance_config.data.get('plugin', {}).get('tombstone', {})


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
                .with_for_update()
            )
        ).all()
        if not rows:
            return 0
        for row in rows:
            row.tombstoned_at, row.tombstone_reason, row.tombstone_idle_days = now, 'workspace_idle', current[0]
            row.runtime_revision += 1
        await upsert_workspace_metadata(uow, scope, NOTICE, now.isoformat() + 'Z')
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
            bindings = await ap.workspace_service.list_active_execution_bindings()
            dry_run = options(ap).get('dry_run', True)
            workspaces = installations = failures = 0
            for start in range(0, len(bindings), 4):
                results = await asyncio.gather(
                    *(
                        sweep_one(ap, ap.plugin_connector._execution_from_binding(binding), dry_run=dry_run)
                        for binding in bindings[start : start + 4]
                    ),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, Exception):
                        failures += 1
                        ap.logger.warning('Plugin tombstone workspace scan failed: %s', result)
                    elif result:
                        workspaces += 1
                        installations += result
            ap.logger.info(
                'Plugin tombstone dry_run=%s workspaces=%d installations=%d failures=%d',
                dry_run,
                workspaces,
                installations,
                failures,
            )
        except Exception:
            ap.logger.exception('Plugin tombstone scan failed')
        await asyncio.sleep(3600)


async def restore(ap, execution, target=None):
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
            await uow.session.scalars(sa.select(Setting).where(Setting.workspace_uuid == scope).with_for_update())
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
            raise ValueError(f'Maximum number of extensions ({limit}) reached')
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
            return
        if not any(row.tombstoned_at for row in rows):
            await delete_workspace_metadata(uow, scope, [NOTICE])
    try:
        await ap.plugin_connector._synchronize_workspace(execution)
        for _, _, author, name, enabled, *_ in restoring:
            if enabled:
                await ap.plugin_connector._wait_for_installed_plugin_ready(author, name, None)
    except Exception:
        async with ap.persistence_mgr.tenant_uow(scope) as uow:
            await workspace_row(uow, scope)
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
        await ap.plugin_connector._synchronize_workspace(execution)
        raise
    async with ap.persistence_mgr.tenant_uow(scope) as uow:
        await upsert_workspace_metadata(
            uow, scope, RESTORED, datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat()
        )
