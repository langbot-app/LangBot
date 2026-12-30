"""Offline, per-workspace cutover. Drain ingress and stop all writers before apply/rollback."""

import argparse
import asyncio
import json
import os
from copy import deepcopy
from uuid import uuid4

import sqlalchemy as sa
from packaging.version import InvalidVersion, Version
from sqlalchemy.ext.asyncio import create_async_engine

from ..entity.persistence.agent import Agent
from ..entity.persistence.agent_run import AgentRun
from ..entity.persistence.bot import Bot
from ..entity.persistence.metadata import WorkspaceMetadata
from ..entity.persistence.pipeline import LegacyPipeline
from ..entity.persistence.plugin import PluginSetting
from ..entity.persistence.rag import KnowledgeBase
from ..entity.persistence.workflow import Workflow, WorkflowVersion
from .tenant_uow import TENANT_SETTING

OLD = 'langbot-team/AgenticRAG'
TOOL = 'query_knowledge'
LOCAL = 'plugin:langbot-team/LocalAgent/default'
KEY = 'migration.agentic_rag.v1'
PROCESSORS = {'pipeline': LegacyPipeline.__table__, 'agent': Agent.__table__}
PLUGINS = PluginSetting.__table__
JOURNAL = WorkspaceMetadata.__table__


def references(value, path):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from references(item, f'{path}.{key}')
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from references(item, f'{path}[{i}]')
    elif isinstance(value, str) and (TOOL in value or 'AgenticRAG' in value):
        yield path


def active(row):
    return bool(row and row['enabled'] and not row['tombstoned_at'])


def version(row):
    return ((row or {}).get('install_info', {}).get('_manifest') or {}).get('metadata', {}).get('version')


def replacement_ready(row):
    try:
        return active(row) and Version(str(version(row))) >= Version('0.2.24')
    except InvalidVersion:
        return False


def included(selection, flag='enable_all'):
    return selection.get(flag, True) is True or any(
        (p.get('author'), p.get('name')) == ('langbot-team', 'AgenticRAG') for p in selection.get('plugins', [])
    )


def entries(bots, uid):
    yield 'direct', True
    for bot in bots:
        for route in bot['event_bindings']:
            if route.get('target_type') != 'pipeline' or route.get('target_uuid') != uid:
                continue
            policy = {**bot['message_policy'].get('plugins', {}), **((route.get('policy') or {}).get('plugins') or {})}
            yield f'{bot["uuid"]}/{route["id"]}', included(policy)


def plan(kind, row, bots, bases, grants, snapshot, report):
    """Only a verified official call grant can change automatic retrieval."""
    uid = row['uuid']
    path = f'{kind}.{uid}'
    config = deepcopy(row['config'])
    ai = config.get('ai', {}) if kind == 'pipeline' else config
    runner = (ai.get('runner') or {}).get('id')
    options = ai.get('runner_config', {}).get(runner, {})
    issues = report['manual']
    if row.get('kind', kind) != kind or runner != LOCAL:
        issues.extend(references(config, path + '.config'))
        return

    # The three selectors below are resolved by source, not by matching text.
    excluded = config.get('excluded_tools') if kind == 'agent' else None
    allowed = config.get('allowed_tools') if kind == 'agent' else None
    root = path + '.config'
    prefix = root + '.ai' if kind == 'pipeline' else root
    selectors = (root + '.excluded_tools[', root + '.allowed_tools[', f'{prefix}.runner_config.{LOCAL}.tools[')
    issues.extend(ref for ref in references(config, root) if not ref.startswith(selectors))
    selected = {key for key in options.get('knowledge-bases', []) if key and key != '__none__'}
    info = {'processor': path, 'selected': sorted(selected), 'target': 'unchanged'}
    report['objects'].append(info)
    if allowed is None and excluded is None and options.get('enable-all-tools', True) is not True:
        allowed = options.get('tools', [])
    if not selected or TOOL in (excluded or []) or (allowed is not None and TOOL not in allowed):
        return
    if not included(row.get('extensions_preferences', {}), 'enable_all_plugins'):
        return

    resources = (snapshot or {}).get('resources', {})
    tools = {t['tool_name']: t for t in resources.get('tools', [])}
    tool = tools.get(TOOL, {})
    info['source'] = tool.get('source_id')
    if tool and (tool.get('source'), tool.get('source_id')) != ('plugin', OLD):
        info['reason'] = 'third-party tool'
        return
    if snapshot and not tool and allowed is None:
        return  # Automatic lookup only, with no legacy tool in the effective catalog.
    if 'call' not in tool.get('operations', []):
        issues.append(path + ': verify the tool source with an old-version run')
        return
    if (
        'knowledge' in tools
        or 'knowledge' in (excluded or [])
        or options.get('knowledge-tool-enabled', True) is not True
    ):
        issues.append(path + ': replacement knowledge tool is disabled or conflicting')
        return
    authorized = {k['kb_id'] for k in resources.get('knowledge_bases', []) if 'retrieve' in k['operations']}
    if not {'plugin_tools', 'knowledge.read'} <= grants or selected != authorized or not authorized <= bases:
        issues.append(path + ': missing or out-of-workspace base or changed grants')
        return

    # Only Chat preprocessing suppressed automatic search. An Agent keeps its original mode.
    if kind == 'pipeline' and 'knowledge-auto-retrieve' not in options:
        hooks = dict(entries(bots, uid))
        info['hooks'] = hooks
        if not all(hooks.values()):
            issues.append(path + ': split conflicting routes before cutover')
            return
        # With fallback models a tool can be present even if the primary never used tools.
        model = options.get('model')
        if isinstance(model, dict) and model.get('fallbacks'):
            hints = {m['model_id']: m.get('_context', {}) for m in resources.get('models', [])}
            if hints.get(model.get('primary'), {}).get('supports_tools') is not True:
                issues.append(path + ': verify fallback-only tool availability')
                return
        options['knowledge-auto-retrieve'] = False
    info['target'] = 'mixed' if options.get('knowledge-auto-retrieve', True) else 'on-demand'
    for owner, key in ((config, 'allowed_tools'), (options, 'tools')):
        if TOOL in (owner.get(key) or []):
            owner[key] = [name for name in owner[key] if name != TOOL]
    return config


async def migrate(conn, workspace, action='preview'):
    if conn.dialect.name == 'postgresql':
        await conn.execute(sa.select(sa.func.set_config(TENANT_SETTING, workspace, True)))

    async def rows(table, *columns):
        stmt = sa.select(*(columns or [table])).where(table.c.workspace_uuid == workspace)
        return (await conn.execute(stmt)).mappings().all()

    report = {'workspace': workspace, 'objects': [], 'manual': [], 'status': 'preview'}
    issues = report['manual']
    installed = {f'{r["plugin_author"]}/{r["plugin_name"]}': r for r in await rows(PLUGINS)}
    old = installed.get(OLD)
    local = installed.get('langbot-team/LocalAgent')
    report.update(installed=bool(old), enabled=active(old), local_version=version(local))
    journal = JOURNAL.c.workspace_uuid == workspace
    journal &= JOURNAL.c.key == KEY
    backup = await conn.scalar(sa.select(JOURNAL.c.value).where(journal))
    if backup and (not old or old['tombstoned_at']):
        return {**report, 'status': 'blocked', 'manual': ['restore archived installation before rollback']}
    if not old or (not active(old) and not backup):
        return {**report, 'status': 'inactive' if old else 'absent'}
    pending = sa.select(AgentRun.run_id).where(
        AgentRun.workspace_id == workspace, AgentRun.status.notin_(['completed', 'failed', 'timeout', 'cancelled'])
    )
    if await conn.scalar(pending.limit(1)):
        issues.append('drain unfinished runs')
    identity = PLUGINS.c.workspace_uuid == workspace
    identity &= PLUGINS.c.installation_uuid == old['installation_uuid']
    if backup:
        saved = json.loads(backup)
        if active(old) or saved['installation'] != [
            old['installation_uuid'],
            old['artifact_digest'],
            old['runtime_revision'],
        ]:
            issues.append('installation changed since cutover')
        for item in saved['changes']:
            table = PROCESSORS[item['kind']]
            target = (table.c.workspace_uuid == workspace) & (table.c.uuid == item['uuid'])
            if await conn.scalar(sa.select(table.c.config).where(target)) != item['after']:
                issues.append(item['uuid'] + ': configuration changed since cutover')
        if action != 'rollback' and not replacement_ready(local):
            issues.append('replacement unavailable since cutover')
        if issues or action != 'rollback':
            return {**report, 'status': 'blocked' if issues else 'already applied'}
        for item in saved['changes']:
            await write_config(conn, workspace, item, 'before')
        await conn.execute(
            PLUGINS.update().where(identity).values(enabled=True, runtime_revision=old['runtime_revision'] + 1)
        )
        await conn.execute(JOURNAL.delete().where(journal))
        return {**report, 'status': 'rolled back', 'enabled': True}
    if action == 'rollback':
        return {**report, 'status': 'nothing to restore'}
    if version(old) != '0.1.8':
        issues.append('verify legacy package version')
    if old['permission_grants'] is not None and 'knowledge.read' not in old['permission_grants'].get(
        'capabilities', []
    ):
        issues.append('legacy installation cannot read knowledge')
    if not replacement_ready(local):
        issues.append('install and enable LocalAgent >=0.2.24')
    grants = set(((local or {}).get('permission_grants') or {}).get('capabilities', []))
    grants &= set(((local or {}).get('permission_declaration') or {}).get('capabilities', []))
    if not grants:
        issues.append('verify LocalAgent installation grants')
    bots = await rows(Bot.__table__, Bot.uuid, Bot.message_policy, Bot.event_bindings)
    bases = {
        k.uuid
        for k in await rows(KnowledgeBase.__table__, KnowledgeBase.uuid, KnowledgeBase.deleting)
        if not k.deleting
    }
    for table in (Workflow.__table__, WorkflowVersion.__table__):
        for w in await rows(table, table.c.uuid, table.c.graph):
            issues.extend(references(w.graph, f'{table.name}.{w.uuid}.graph'))
    for name, setting in installed.items():
        issues.extend(references(setting['config'], f'plugins.{name}.config'))
    changes = []
    for kind, table in PROCESSORS.items():
        for row in await rows(table):
            uid = row['uuid']
            # Order by ledger sequence. Do not scan or export conversation text.
            probe = (
                sa.select(AgentRun.authorization_json)
                .where(
                    AgentRun.workspace_id == workspace,
                    AgentRun.runner_id == LOCAL,
                    AgentRun.status == 'completed',
                    AgentRun.created_at >= max(old['updated_at'], row['updated_at']),
                    AgentRun.agent_id == uid,
                )
                .order_by(AgentRun.id.desc())
                .limit(1)
            )
            snapshot = json.loads(await conn.scalar(probe) or 'null')
            if snapshot and (snapshot.get('processor_type'), snapshot.get('processor_id')) != (kind, uid):
                snapshot = None
            after = plan(kind, row, bots, bases, grants, snapshot, report)
            if after and after != row['config']:
                changes.append({'kind': kind, 'uuid': uid, 'before': row['config'], 'after': after})
    if issues or action != 'apply':
        return {**report, 'status': 'blocked' if issues else 'preview'}
    revision = old['runtime_revision'] + 1
    saved = {'installation': [old['installation_uuid'], old['artifact_digest'], revision], 'changes': changes}
    await conn.execute(JOURNAL.insert().values(workspace_uuid=workspace, key=KEY, value=json.dumps(saved)))
    for item in changes:
        await write_config(conn, workspace, item, 'after')
    await conn.execute(PLUGINS.update().where(identity).values(enabled=False, runtime_revision=revision))
    return {**report, 'status': 'applied', 'enabled': False}


async def write_config(conn, workspace, item, side):
    table = PROCESSORS[item['kind']]
    values = {'config': item[side]}
    if 'config_revision' in table.c:
        values['config_revision'] = uuid4().hex
    stmt = table.update().where(table.c.workspace_uuid == workspace, table.c.uuid == item['uuid'])
    if (await conn.execute(stmt.values(**values))).rowcount != 1:
        raise RuntimeError('processor changed during cutover')


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workspace')
    parser.add_argument('action', choices=['preview', 'apply', 'rollback'], nargs='?', default='preview')
    args = parser.parse_args()
    engine = create_async_engine(os.environ['LANGBOT_MIGRATION_URL'], hide_parameters=True)
    try:
        async with engine.begin() as conn:
            report = await migrate(conn, args.workspace, args.action)
        print(json.dumps(report, indent=2))
        if report['manual']:
            raise SystemExit(2)
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
