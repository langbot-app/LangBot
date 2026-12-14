"""Reserve bounded conversation directories and retire inactive ones."""

from __future__ import annotations

import datetime as dt
import json
import re
from contextlib import asynccontextmanager

from langbot_plugin.box.errors import BoxValidationError

from ..entity.persistence.workspace import WorkspaceExecutionState
from ..i18n import t
from ..persistence.dialect import lock_rows_for_write
from ..persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from .connector import _get_box_config

_KEY = 'agent_box_directories_v1'
_NAME = re.compile(r'agent-[0-9a-f]{26}')
_BATCH = 16


@asynccontextmanager
async def _directories(box, context):
    """Serialize admission with expiry without holding a DB transaction across Box RPC."""
    db = box.ap.persistence_mgr
    workspace = context.workspace_uuid
    async with db.tenant_uow(workspace) as uow:
        await lock_rows_for_write(uow, WorkspaceExecutionState, WorkspaceExecutionState.workspace_uuid == workspace)
        raw = await get_workspace_metadata(uow, workspace, _KEY)
        entries = json.loads(raw) if raw else {}
        yield entries
        updated = json.dumps(entries, separators=(',', ':'))
        if updated != (raw or '{}'):
            await upsert_workspace_metadata(uow, workspace, _KEY, updated, target=db)


async def reserve_agent_directory(box, context, name, backend):
    """A failed or uncertain first acquisition still consumes a slot until idle reconciliation."""
    config = _get_box_config(box.ap)
    policy = config.get('agent_workspaces', {})
    provider = config.get('workspace_storage', {}).get('provider', 'local')
    if (
        not policy.get('enabled')
        or not _NAME.fullmatch(name)
        or backend not in ('nsjail', 'docker', 'opensandbox')
        or (backend == 'opensandbox') != (provider == 'opensandbox')
    ):
        raise BoxValidationError(t('Invalid Agent workspace reservation'))
    async with _directories(box, context) as entries:
        existing = entries.get(name)
        if existing is None:
            if len(entries) >= policy.get('max_directories', 32):
                raise BoxValidationError(t('Agent workspace directory limit reached'))
        elif existing.get('deleting') or existing['provider'] != provider:
            raise BoxValidationError(t('Agent workspace is being retired or requires migration'))
        entries[name] = {'used': dt.datetime.now(dt.UTC).timestamp(), 'backend': backend, 'provider': provider}


async def cleanup_idle_agent_directories(box, context, *, now=None):
    """Recheck and claim an expired entry before deleting only a sleeping directory."""
    config = _get_box_config(box.ap)
    policy = config.get('agent_workspaces', {})
    days = policy.get('retention_days', 30)
    if not policy.get('enabled') or not days:
        return 0
    provider = config.get('workspace_storage', {}).get('provider', 'local')
    now = now or dt.datetime.now(dt.UTC)
    cutoff = (now - dt.timedelta(days=days)).timestamp()
    async with box.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        raw = await get_workspace_metadata(uow, context.workspace_uuid, _KEY)
    if not raw:
        return 0
    records = json.loads(raw)
    # Rotate deferred entries behind unvisited ones without extending their retention.
    expired = sorted(
        (item.get('checked', item['used']), item['used'], name)
        for name, item in records.items()
        if item['used'] <= cutoff and item['provider'] == provider and _NAME.fullmatch(name)
    )
    if not expired:
        return 0
    execution = await box.require_workspace_sandbox(context)
    features = (await box.get_status(context)).get('features') or ()
    if (
        'agent_workspace_turn' not in features
        or ('juicefs_workspace' in features) != (provider == 'juicefs')
        or (provider == 'juicefs' and 'juicefs_auto_mount' not in features)
        or ('opensandbox_workspace' in features) != (provider == 'opensandbox')
    ):
        return 0
    action = box._action_context(execution)
    selection = await box.resolve_workspace_selection(context)
    count = 0
    candidates = [
        (used, name)
        for _, used, name in expired
        if records[name]['backend'] == selection['backend']
        and records[name].get('deleting', 0) <= now.timestamp() - 3600
    ]
    for used, name in candidates[:_BATCH]:
        async with _directories(box, context) as entries:
            entry = entries.get(name)
            if not entry or entry['used'] != used or entry['backend'] != selection['backend']:
                continue
            # Reconcile a lost response on a later maintenance pass.
            if entry.get('deleting', 0) > now.timestamp() - 3600:
                continue
            entry['checked'] = entry['deleting'] = now.timestamp()
        deleted = False
        deleting = False
        try:
            state = await box.client.get_durable_workspace(name, action_context=action)
            if state.get('awake'):
                continue
            if state.get('exists') is False:
                deleted = True
            else:
                payload = box._workspace_backend_payload(
                    {
                        'session_id': name,
                        'durable_workspace': name,
                        'workspace_quota_mb': await box.assistant._quota(context),
                    },
                    selection,
                )
                deleting = True
                deleted = await box.client.delete_durable_workspace(
                    box.build_spec(payload), action_context=action, only_if_asleep=True
                )
                deleting = False
        except Exception as exc:
            # Do not grant another owner the slot on an ambiguous RPC outcome.
            box.ap.logger.warning(f'Agent workspace cleanup deferred: {type(exc).__name__}')
        finally:
            async with _directories(box, context) as entries:
                if entries.get(name) == entry:
                    if deleted:
                        del entries[name]
                        count += 1
                    elif not deleting:
                        del entries[name]['deleting']
    return count
