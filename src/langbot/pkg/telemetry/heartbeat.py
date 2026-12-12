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
import os
import re
import time
import typing
from datetime import datetime, timezone

import sqlalchemy

from ..utils import constants, platform as platform_utils
from . import usage

if typing.TYPE_CHECKING:
    from ..core import app as core_app


HEARTBEAT_INTERVAL_SECONDS = 24 * 3600


class WorkspaceResourceSnapshot(typing.TypedDict):
    workspace_uuid: str
    bot_count: int
    pipeline_count: int
    knowledge_base_count: int
    plugin_count: int
    mcp_server_count: int
    extension_count: int
    skill_count: int
    agent_count: int
    event_processor_count: int
    plugin_processor_count: int
    event_binding_count: int
    workflow_count: int
    workflow_enabled_count: int
    workflow_table_count: int
    schedule_count: int
    schedule_active_count: int
    schedule_reminder_count: int
    adapters: list[str]
    execution_generation: int


# Agent rows are configuration, not runtime registries, so a Workspace count
# needs one scoped query. The heartbeat runs every five minutes on Cloud; a
# one-hour cache keeps the cost at one bounded query per Workspace per hour
# instead of one per cycle. Unavailable counts stay -1, never a fake zero.
_AGENT_COUNT_CACHE_TTL_SECONDS = 3600
_agent_count_cache: dict[str, tuple[float, dict[str, int]]] = {}


async def _workspace_agent_kind_counts(ap: core_app.Application, workspace_uuid: str) -> dict[str, int]:
    """Count one Workspace's Agents per ``kind``; empty when unavailable."""
    if not workspace_uuid:
        return {}
    now = time.monotonic()
    cached = _agent_count_cache.get(workspace_uuid)
    if cached is not None and cached[0] > now:
        return dict(cached[1])
    counts: dict[str, int] = {}
    try:
        from ..entity.persistence import agent as persistence_agent

        statement = sqlalchemy.select(persistence_agent.Agent.kind, sqlalchemy.func.count()).group_by(
            persistence_agent.Agent.kind
        )
        tenant_uow = getattr(ap.persistence_mgr, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(workspace_uuid):
                result = await ap.persistence_mgr.execute_async(statement)
        else:
            result = await ap.persistence_mgr.execute_async(statement)
        for kind, count in result.all():
            counts[str(kind or 'agent')] = int(count or 0)
        # Workflows and their data tables are configuration rows too.
        from ..entity.persistence import workflow as persistence_workflow

        workflows = persistence_workflow.Workflow
        for key, model, condition in (
            ('workflow', workflows, sqlalchemy.true()),
            ('workflow_enabled', workflows, workflows.is_enabled.is_(True)),
            ('workflow_table', persistence_workflow.WorkflowTable, sqlalchemy.true()),
        ):
            statement = sqlalchemy.select(sqlalchemy.func.count()).select_from(model).where(condition)
            if callable(tenant_uow):
                async with tenant_uow(workspace_uuid):
                    counted = await ap.persistence_mgr.execute_async(
                        statement.where(model.workspace_uuid == workspace_uuid)
                    )
            else:
                counted = await ap.persistence_mgr.execute_async(
                    statement.where(model.workspace_uuid == workspace_uuid)
                )
            counts[key] = int(counted.scalar() or 0)
    except Exception:
        counts = {}
    if counts:
        try:
            counts.update(await _workspace_schedule_counts(ap, workspace_uuid))
        except Exception:
            pass
    _agent_count_cache[workspace_uuid] = (now + _AGENT_COUNT_CACHE_TTL_SECONDS, dict(counts))
    return counts


# Scheduled tasks by who owns them: chat reminders are counted apart from the
# tasks members, plugins and workflow schedules configure.
_SCHEDULE_COUNTS = ('schedule', 'schedule_active', 'schedule_reminder')


async def _workspace_schedule_counts(ap: core_app.Application, workspace_uuid: str) -> dict[str, int]:
    from ..entity.persistence.schedule import ScheduledTask

    task = ScheduledTask
    live = task.status != 'archived'
    configured = sqlalchemy.and_(live, task.owner_type != 'conversation')
    active = sqlalchemy.and_(configured, task.status == 'active', task.enabled.is_(True), task.manual_paused.is_(False))
    reminder = sqlalchemy.and_(live, task.owner_type == 'conversation')
    statement = sqlalchemy.select(
        *(sqlalchemy.func.sum(sqlalchemy.case((condition, 1), else_=0)) for condition in (configured, active, reminder))
    ).where(task.workspace_uuid == workspace_uuid)
    tenant_uow = getattr(ap.persistence_mgr, 'tenant_uow', None)
    if callable(tenant_uow):
        async with tenant_uow(workspace_uuid):
            row = (await ap.persistence_mgr.execute_async(statement)).one()
    else:
        row = (await ap.persistence_mgr.execute_async(statement)).one()
    return {key: int(value or 0) for key, value in zip(_SCHEDULE_COUNTS, row)}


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


async def _count(
    ap: core_app.Application,
    table,
    *,
    cloud_counter: typing.Callable[[], int] | None = None,
) -> int:
    """Count rows in a persistence table; -1 when unavailable."""
    try:
        persistence_mgr = ap.persistence_mgr
        cloud_runtime = getattr(getattr(persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
        if cloud_runtime:
            # The Cloud runtime role deliberately cannot bypass RLS. Counting
            # every tenant by opening one UoW per Workspace turns a best-effort
            # daily heartbeat into thousands of serial SQL statements. The
            # already-loaded runtime registries are authoritative for this
            # process and provide an O(1), connection-free operational count.
            if cloud_counter is None:
                return -1
            return max(int(cloud_counter()), 0)
        result = await ap.persistence_mgr.execute_async(sqlalchemy.select(sqlalchemy.func.count()).select_from(table))
        return int(result.scalar() or 0)
    except Exception:
        return -1


async def _cloud_workspace_resource_counts(ap: core_app.Application, bindings) -> list[WorkspaceResourceSnapshot]:
    """Summarize already-loaded Cloud registries without per-tenant SQL."""
    persistence_mgr = ap.persistence_mgr
    if getattr(getattr(persistence_mgr, 'mode', None), 'value', None) != 'cloud_runtime':
        return []

    counts: dict[str, WorkspaceResourceSnapshot] = {
        binding.workspace_uuid: {
            'workspace_uuid': binding.workspace_uuid,
            **_message_policy_counts([]),
            'bot_count': 0,
            'pipeline_count': 0,
            'knowledge_base_count': 0,
            'plugin_count': 0,
            'mcp_server_count': 0,
            'extension_count': 0,
            'skill_count': 0,
            'agent_count': -1,
            'event_processor_count': -1,
            'plugin_processor_count': 0,
            'event_binding_count': 0,
            'workflow_count': -1,
            'workflow_enabled_count': -1,
            'workflow_table_count': -1,
            'schedule_count': -1,
            'schedule_active_count': -1,
            'schedule_reminder_count': -1,
            'adapters': [],
            'execution_generation': binding.placement_generation,
        }
        for binding in bindings
    }

    adapter_sets: dict[str, set[str]] = {workspace_uuid: set() for workspace_uuid in counts}
    for key, bot in getattr(ap.platform_mgr, '_bots_by_key', {}).items():
        if len(key) >= 2 and key[1] in counts:
            counts[key[1]]['bot_count'] += 1
            for metric, count in _message_policy_counts([bot]).items():
                counts[key[1]][metric] += count
            processors, bindings = _bot_processor_counts([bot])
            counts[key[1]]['plugin_processor_count'] += processors
            counts[key[1]]['event_binding_count'] += bindings
            adapter = getattr(bot, 'adapter', None)
            if adapter is not None and getattr(bot, 'enable', False):
                adapter_sets[key[1]].add(adapter.__class__.__name__)
    for key in getattr(ap.pipeline_mgr, '_pipelines_by_key', {}):
        if len(key) >= 2 and key[1] in counts:
            counts[key[1]]['pipeline_count'] += 1
    for key in getattr(ap.rag_mgr, 'knowledge_bases', {}):
        if len(key) >= 1 and key[0] in counts:
            counts[key[0]]['knowledge_base_count'] += 1
    for key in getattr(ap.tool_mgr.mcp_tool_loader, '_sessions', {}):
        if len(key) >= 2 and key[1] in counts:
            counts[key[1]]['mcp_server_count'] += 1
    for workspace_uuid, installations in getattr(ap.plugin_connector, '_workspace_installations', {}).items():
        if workspace_uuid in counts:
            counts[workspace_uuid]['plugin_count'] = len(installations)
    for key, skills in getattr(ap.skill_mgr, '_skills_by_scope', {}).items():
        if len(key) >= 2 and key[1] in counts:
            counts[key[1]]['skill_count'] += len(skills)

    for workspace_uuid, resource in counts.items():
        resource['extension_count'] = resource['plugin_count'] + resource['mcp_server_count']
        resource['adapters'] = sorted(adapter_sets[workspace_uuid])
        agent_counts = await _workspace_agent_kind_counts(ap, workspace_uuid)
        if agent_counts:
            resource['agent_count'] = int(agent_counts.get('agent', 0))
            resource['event_processor_count'] = int(agent_counts.get('event_processor', 0))
            resource['workflow_count'] = int(agent_counts.get('workflow', -1))
            resource['workflow_enabled_count'] = int(agent_counts.get('workflow_enabled', -1))
            resource['workflow_table_count'] = int(agent_counts.get('workflow_table', -1))
            for key in _SCHEDULE_COUNTS:
                resource[f'{key}_count'] = int(agent_counts.get(key, -1))
    return list(counts.values())


async def build_heartbeat_payload(
    ap: core_app.Application,
    *,
    workspace_uuid: str,
    workspace_create_ts: int = 0,
    workspace_resource: WorkspaceResourceSnapshot | None = None,
) -> dict:
    """Collect one anonymous Workspace profile snapshot."""
    from ..entity.persistence import bot as persistence_bot
    from ..entity.persistence import mcp as persistence_mcp
    from ..entity.persistence import pipeline as persistence_pipeline
    from ..entity.persistence import rag as persistence_rag

    config = ap.instance_config.data if ap.instance_config else {}

    features: dict = {
        'deploy_platform': platform_utils.get_platform(),
        'database': config.get('database', {}).get('use', 'sqlite'),
        'vdb': (config.get('vdb') or {}).get('use') or 'none',
    }

    # Box / sandbox profile
    try:
        box_service = getattr(ap, 'box_service', None)
        if box_service is not None:
            box_info: dict = {
                'enabled': bool(box_service.enabled),
                'available': bool(box_service.available),
            }
            box_cfg = config.get('box', {})
            box_info['backend'] = box_cfg.get('backend', 'local')
            box_info['shares_fs'] = False
            features['box'] = box_info
    except Exception:
        pass

    # Bots / adapters (adapter type names only). The Cloud snapshot already
    # counts these per Workspace and overrides them below; scanning every bot
    # of the instance once per Workspace is O(workspaces x bots) and starved
    # the Cloud event loop (LANG-752).
    try:
        platform_mgr = getattr(ap, 'platform_mgr', None)
        if workspace_resource is None and platform_mgr is not None and getattr(platform_mgr, 'bots', None) is not None:
            enabled_bots = [bot for bot in platform_mgr.bots if getattr(bot, 'enable', False)]
            features['bot_count'] = len(platform_mgr.bots)
            features.update(_message_policy_counts(platform_mgr.bots))
            adapters = sorted({bot.adapter.__class__.__name__ for bot in enabled_bots if getattr(bot, 'adapter', None)})
            features['adapters'] = adapters
            processors, bindings = _bot_processor_counts(platform_mgr.bots)
            features['plugin_processor_count'] = processors
            features['event_binding_count'] = bindings
    except Exception:
        pass

    # Resource counts
    features['pipeline_count'] = await _count(
        ap,
        persistence_pipeline.LegacyPipeline,
        cloud_counter=lambda: len(ap.pipeline_mgr._pipelines_by_key),
    )
    features['mcp_server_count'] = await _count(
        ap,
        persistence_mcp.MCPServer,
        cloud_counter=lambda: len(ap.tool_mgr.mcp_tool_loader._sessions),
    )
    features['knowledge_base_count'] = await _count(
        ap,
        persistence_rag.KnowledgeBase,
        cloud_counter=lambda: len(ap.rag_mgr.knowledge_bases),
    )
    if 'bot_count' not in features:
        features['bot_count'] = await _count(
            ap,
            persistence_bot.Bot,
            cloud_counter=lambda: len(ap.platform_mgr._bots_by_key),
        )

    # Scoped Cloud counts are already available; never issue tenantless RPCs.
    try:
        plugin_connector = getattr(ap, 'plugin_connector', None)
        if workspace_resource is None and plugin_connector is not None:
            plugins = await plugin_connector.list_plugins()
            features['plugin_count'] = len(plugins)
    except Exception:
        features['plugin_count'] = -1

    # Skill count (from the Core SkillRepository cache)
    try:
        skill_mgr = getattr(ap, 'skill_mgr', None)
        if skill_mgr is not None:
            features['skill_count'] = skill_mgr.total_cached_skill_count()
    except Exception:
        pass

    # Agent processors: configuration rows, so one scoped count per Workspace.
    # The Cloud snapshot supplies these already and overrides below.
    if workspace_resource is None:
        agent_counts = await _workspace_agent_kind_counts(ap, workspace_uuid)
        features['agent_count'] = int(agent_counts.get('agent', 0)) if agent_counts else -1
        features['event_processor_count'] = int(agent_counts.get('event_processor', 0)) if agent_counts else -1
        features['workflow_count'] = int(agent_counts.get('workflow', -1)) if agent_counts else -1
        features['workflow_enabled_count'] = int(agent_counts.get('workflow_enabled', -1)) if agent_counts else -1
        features['workflow_table_count'] = int(agent_counts.get('workflow_table', -1)) if agent_counts else -1
        for key in _SCHEDULE_COUNTS:
            features[f'{key}_count'] = int(agent_counts.get(key, -1)) if agent_counts else -1

    if workspace_resource is not None:
        features.update({key: value for key, value in workspace_resource.items() if key != 'workspace_uuid'})

    features['kb_engines'] = []
    try:
        features['kb_engines'] = sorted(
            {
                kb.get_knowledge_engine_plugin_id()[:64]
                for (ws, _kb_uuid), kb in ap.rag_mgr.knowledge_bases.items()
                if ws == workspace_uuid and kb.get_knowledge_engine_plugin_id()
            }
        )[:16]
    except Exception:
        pass
    features['kb_file_count'] = -1
    cloud_runtime = getattr(getattr(ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
    if not cloud_runtime:
        try:
            result = await ap.persistence_mgr.execute_async(
                sqlalchemy.select(sqlalchemy.func.count())
                .select_from(persistence_rag.File)
                .where(persistence_rag.File.workspace_uuid == workspace_uuid)
            )
            features['kb_file_count'] = result.scalar() or 0
        except Exception:
            pass
    for field, pattern in (('deploy_source', r'[a-z0-9_-]{1,32}'), ('deploy_tool_version', r'[0-9A-Za-z.+_-]{1,32}')):
        value = os.environ.get(f'LANGBOT_{field.upper()}', '')
        if re.fullmatch(pattern, value):
            features[field] = value
    if usage.enabled(ap):
        try:
            alert_service = getattr(ap, 'alert_service', None)
            if alert_service is not None:
                settings = await asyncio.wait_for(alert_service._settings(workspace_uuid), timeout=1.0)
                usage.inc(
                    ap,
                    workspace_uuid,
                    'alert.state',
                    enabled='yes' if alert_service.enabled() and settings['enabled'] else 'no',
                    channel=settings['email_channel'],
                )
        except Exception:
            pass
    batch = usage.take_batch(workspace_uuid) if usage.enabled(ap) else None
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
        'workspace_create_ts': workspace_create_ts,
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


async def build_heartbeat_payloads(ap: core_app.Application) -> list[dict]:
    """Build one heartbeat per active Workspace."""
    bindings = await ap.workspace_service.list_active_execution_bindings()
    workspace_uuids = sorted({binding.workspace_uuid for binding in bindings})
    cloud_runtime = getattr(getattr(ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
    if len(workspace_uuids) == 1 and not cloud_runtime:
        ap._telemetry_default_workspace = workspace_uuids[0]
    workspace_create_ts = {
        binding.workspace_uuid: _workspace_created_timestamp(getattr(binding, 'workspace_created_at', None))
        for binding in bindings
    }
    resources = {
        resource['workspace_uuid']: resource for resource in await _cloud_workspace_resource_counts(ap, bindings)
    }
    return [
        await build_heartbeat_payload(
            ap,
            workspace_uuid=workspace_uuid,
            workspace_create_ts=workspace_create_ts.get(workspace_uuid, 0),
            workspace_resource=resources.get(workspace_uuid),
        )
        for workspace_uuid in workspace_uuids
    ]


async def heartbeat_loop(ap: core_app.Application) -> None:
    """Send one heartbeat shortly after startup, then daily."""
    # Small delay so managers (platform, skills, plugins) finish loading first
    await asyncio.sleep(30)
    while True:
        try:
            for payload in await build_heartbeat_payloads(ap):
                # Heartbeats are a daily bounded batch, not best-effort query events.
                # Await each send so the TelemetryManager's 8-task queue cannot drop
                # Workspaces after the first batch.
                # Sending every Workspace of a Cloud instance takes most of an hour, so
                # take the counters again right before sending: what happened since the
                # payloads were built goes out now, not a whole pass later.
                batch = usage.take_batch(payload['workspace_uuid']) if usage.enabled(ap) else None
                if batch:
                    payload['features']['usage'] = batch
                else:
                    payload['features'].pop('usage', None)
                try:
                    sent = await ap.telemetry.send(payload)
                except Exception:
                    usage.nack(payload['workspace_uuid'], batch)
                    raise
                if sent is True:
                    usage.ack(payload['workspace_uuid'], batch)
                else:
                    usage.nack(payload['workspace_uuid'], batch)
        except Exception as e:
            try:
                ap.logger.debug(f'Telemetry heartbeat failed: {e}')
            except Exception:
                pass
        # Cloud dashboards need fresh scoped snapshots, including Workspaces
        # discovered after startup. A transient startup/projection failure must
        # not suppress synchronization for an entire day.
        cloud_runtime = getattr(getattr(ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
        await asyncio.sleep(heartbeat_interval(cloud_runtime))


def heartbeat_interval(cloud_runtime: bool) -> int:
    try:
        return max(30, int(os.environ['LANGBOT_TELEMETRY_HEARTBEAT_SECONDS']))
    except (KeyError, ValueError):
        return 300 if cloud_runtime else HEARTBEAT_INTERVAL_SECONDS
