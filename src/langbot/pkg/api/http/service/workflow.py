"""Workflow service: Workspace-scoped CRUD and execution of workflow processors."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlalchemy

from ....entity.persistence import workflow as persistence_workflow
from ....entity.persistence.bot import Bot
from ....entity.persistence.agent import Agent
from ....entity.persistence.pipeline import LegacyPipeline
from ...graph_secrets import masked_leftovers, restore_graph
from ....workflow.receipts import SECRET_MASK, WorkflowExecutionFailedError, hide, plain_text, secret_settings
from ....workflow.graph import CATALOG, reachable, validate
from ....workflow.flow import blocking_issue, execute_flow
from ....workflow.triggers import (
    every_as_cron,
    next_every_slot,
    run_at_instant,
    derive_triggers,
    event_patterns,
    start_for_event,
    triggers_of,
    upgrade_graph,
    validate_triggers,
)
from ....workflow import access, checkpoint
from ....workflow.memory import RunMemory
from ...application.workflow_catalog import step_operations
from ...application.contracts import ApplicationAPIError, ApplicationAPIException
from ...application.workflow_operations import bind
from ...authz import Permission, require_permission
from ....workflow.runtime import WorkflowRuntime
from ....workflow.values import YES_NO
from ....telemetry.execution import describe_exception, is_cancellation
from ....telemetry.execution import ingress as execution_ingress
from ....telemetry.execution import record as record_execution
from ....telemetry.trace import stage_scope
from ....i18n.workspace import get_workspace_language
from ....entity.persistence.model import ASRModel, LLMModel, TTSModel
from ...context import ExecutionContext, PrincipalContext, PrincipalType
from . import workflow_usage
from .tenant import TenantContext, require_workspace_uuid, scope_statement

BASIC_STEPS = tuple(CATALOG)


def _utcnow():
    # Run times are naive UTC like every other monitoring record.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _check_once_times(values, stored=None):
    """Reject new past occurrences and identify starts whose old time is retired."""
    if 'triggers' not in values and 'timezone' not in values:
        return set()

    def occurrences(definition):
        return {
            (trigger.get('start'), run_at_instant(trigger['run_at'], definition.get('timezone')))
            for trigger in triggers_of(definition, 'schedule')
            if trigger.get('run_at')
        }

    # An unchanged start may already have fired. A timezone edit alone can
    # move the same wall clock to a different instant.
    previous = stored or {}
    before, after = occurrences(previous), occurrences({**previous, **values})
    now = datetime.now(timezone.utc)
    for _, instant in after - before:
        if instant <= now:
            raise ValueError('once run_at must be in the future')
    return {key for key, _ in before - after}


def _notify_inflight(workspace):
    try:
        from ....utils.inflight import inflight_hub

        inflight_hub.notify(workspace)
    except Exception:
        pass


# Versions kept for each workflow; older ones are dropped when a new one is saved.
MAX_VERSIONS = 50


def initial_graph():
    return {'nodes': [{'id': 'start', 'type': 'start', 'name': '', 'config': {'type': 'message'}}], 'edges': []}


def without_secrets(graph):
    """A graph copy whose webhook starts get their own secret when saved."""
    graph = {
        **graph,
        'settings': [
            {**item, 'value': ''} if isinstance(item, dict) and item.get('type') == 'secret' else item
            for item in graph.get('settings') or []
        ],
    }
    return {
        **graph,
        'nodes': [
            {**node, 'config': {key: value for key, value in node['config'].items() if key != 'secret'}}
            if isinstance(node, dict) and node.get('type') == 'start' and isinstance(node.get('config'), dict)
            else node
            for node in graph.get('nodes', [])
        ],
    }


def public_graph(graph):
    """A graph to show: the values of secret settings stay on the server."""
    if not isinstance(graph, dict) or not graph.get('settings'):
        return graph
    return {
        **graph,
        'settings': [
            {**item, 'value': SECRET_MASK if item.get('value') else ''}
            if isinstance(item, dict) and item.get('type') == 'secret'
            else item
            for item in graph['settings']
        ],
    }


def public_workflow(data):
    """A response about a workflow without its secrets."""
    if isinstance(data.get('workflow'), dict) and 'graph' in data['workflow']:
        data = {**data, 'workflow': {**data['workflow'], 'graph': public_graph(data['workflow']['graph'])}}
    return data


def keep_secrets(graph, stored):
    kept = secret_settings(stored)
    secrets = {
        node['id']: node['config']['secret']
        for node in stored.get('nodes', [])
        if node.get('type') == 'start' and (node.get('config') or {}).get('secret')
    }
    graph = restore_graph(graph, stored)
    for item in graph.get('settings') or []:
        if isinstance(item, dict) and item.get('type') == 'secret' and item.get('value') == SECRET_MASK:
            item['value'] = kept.get(item.get('key'), '')
    for node in graph.get('nodes') or []:
        config = node.get('config') if isinstance(node, dict) else None
        if not isinstance(config, dict) or config.get('type') != 'webhook' or node.get('id') not in secrets:
            continue
        if config.get('secret') in (None, '', SECRET_MASK):
            config['secret'] = secrets[node['id']]
    return graph


class WorkflowService:
    """Workflow processors owned by a Workspace."""

    DEFAULT_MAX_EXECUTION_TIME = 300

    def __init__(self, ap) -> None:
        self.ap = ap
        self._queues = weakref.WeakValueDictionary()

    async def get_workflows(
        self,
        context: TenantContext,
        sort_by: str = 'created_at',
        sort_order: str = 'DESC',
    ) -> list[dict]:
        model = persistence_workflow.Workflow
        column = {'updated_at': model.updated_at, 'name': model.name}.get(sort_by, model.created_at)
        statement = scope_statement(sqlalchemy.select(model), model, context).order_by(
            column.asc() if sort_order == 'ASC' else column.desc()
        )
        result = await self.ap.persistence_mgr.execute_async(statement)
        return [
            {
                **{key: getattr(row, key) for key in ('uuid', 'name', 'description', 'emoji')},
                'updated_at': row.updated_at.isoformat(),
                'event_patterns': event_patterns({'triggers': row.triggers}),
                'step_count': len(row.graph.get('nodes', []))
                if isinstance(row.graph, dict) and isinstance(row.graph.get('nodes'), list)
                else 0,
            }
            for row in result.all()
        ]

    async def workflows_with_trigger(self, context, kind: str) -> list[dict]:
        """Workflows of the Workspace that declare a trigger of ``kind``."""
        model = persistence_workflow.Workflow
        rows = await self.ap.persistence_mgr.execute_async(scope_statement(sqlalchemy.select(model), model, context))
        workflows = []
        for row in rows.all():
            triggers = row.triggers if isinstance(row.triggers, list) else []
            if any(isinstance(item, dict) and item.get('type') == kind for item in triggers):
                workflows.append(self._serialize(row))
        return workflows

    async def command_workflows(self, context) -> list[dict]:
        return await self.workflows_with_trigger(context, 'command')

    async def get_workflow(self, context: TenantContext, workflow_uuid: str) -> dict | None:
        model = persistence_workflow.Workflow
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(sqlalchemy.select(model).where(model.uuid == workflow_uuid), model, context)
        )
        row = result.first()
        return None if row is None else self._serialize(row)

    def _serialize(self, row):
        workflow = self.ap.persistence_mgr.serialize_model(
            persistence_workflow.Workflow, row, masked_columns=['workspace_uuid']
        )
        workflow.pop('delegation_approval', None)
        graph = upgrade_graph(workflow['graph'], workflow.get('triggers'))
        if graph is not workflow['graph']:
            # Saved before starts carried their trigger.
            workflow.update(graph=graph, triggers=derive_triggers(graph))
        return workflow

    async def create_workflow(self, context: TenantContext, workflow_data: dict) -> str:
        return await self._create(context, workflow_data, 'create')

    async def _create(self, context, workflow_data, action):
        workspace_uuid = require_workspace_uuid(context)
        from .workspace_limits import ensure_processor_capacity

        await ensure_processor_capacity(self.ap, context, workspace_uuid, 'workflow', self)

        workflow_uuid = str(uuid.uuid4())
        data = dict(workflow_data)
        data.setdefault('graph', {**initial_graph(), 'nodes': [{**initial_graph()['nodes'][0], 'config': {}}]})
        values = self.definition_values(data)
        self.check_masked(values.get('graph'))
        self.check_grants(context, None, values.get('graph'))
        _check_once_times(values)
        from ....workflow.delegation import approve

        approval = await approve(self.ap, context, values['graph'])
        values.setdefault('name', 'New Workflow')
        values.setdefault('emoji', '🔄')
        async with self.ap.persistence_mgr.tenant_write_uow(workspace_uuid, operation='workflow.version'):
            await self.ap.persistence_mgr.execute_async(
                sqlalchemy.insert(persistence_workflow.Workflow).values(
                    **values, uuid=workflow_uuid, workspace_uuid=workspace_uuid, delegation_approval=approval
                )
            )
            await self._save_version(context, workflow_uuid)
        workflow_usage.workflow_saved(self.ap, context, workspace_uuid, action, None, values['graph'])
        await self._reconcile_schedules(workspace_uuid, workflow_uuid, await self.get_workflow(context, workflow_uuid))
        return workflow_uuid

    @staticmethod
    def definition_values(data):
        values = {
            key: data[key] for key in ('name', 'description', 'emoji', 'graph', 'triggers', 'timezone') if key in data
        }
        if 'graph' in values and not isinstance(values['graph'], dict):
            raise ValueError('graph must be an object')
        if 'triggers' in values:
            # Shorthand for a graph whose single start has no trigger yet.
            if 'graph' not in values:
                raise ValueError('Set triggers on the start steps of the graph')
            validate_triggers(values['triggers'])
        if 'graph' in values:
            graph = upgrade_graph(values['graph'], values.get('triggers'))
            if graph is values['graph'] and any('start' not in trigger for trigger in values.get('triggers', [])):
                raise ValueError('Set triggers on the start steps of the graph')
            values.update(graph=graph, triggers=derive_triggers(graph))
        if 'timezone' in values:
            try:
                ZoneInfo(values['timezone'])
            except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
                raise ValueError('Unknown workflow timezone') from exc
        return values

    async def update_workflow(self, context, workflow_uuid, workflow_data, *, note=None):
        workspace = require_workspace_uuid(context)
        model = persistence_workflow.Workflow
        notify = None
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.version') as uow:
            await uow.execute(
                sqlalchemy.update(model)
                .where(model.workspace_uuid == workspace, model.uuid == workflow_uuid)
                .values(updated_at=model.updated_at)
            )
            stored, values, retired = await self._update_definition(context, workflow_uuid, workflow_data, note)
            if retired:
                from ....persistence.repositories.schedule import SchedulerRepository

                repository = getattr(getattr(self.ap, 'scheduler_mgr', None), 'repository', None)
                if repository is None:
                    repository = SchedulerRepository(self.ap.persistence_mgr)
                notify = await repository.retire_workflow_occurrences(uow, workspace, workflow_uuid, retired)
        if notify:
            await notify()
        changed = {key for key, value in values.items() if stored.get(key) != value}
        if changed - {'triggers'}:
            workflow_usage.workflow_saved(
                self.ap,
                context,
                workspace,
                'restore' if (note or '').startswith('restore:') else 'update',
                stored['graph'],
                values.get('graph', stored['graph']),
            )
        await self._reconcile_schedules(workspace, workflow_uuid, await self.get_workflow(context, workflow_uuid))

    async def _update_definition(self, context, workflow_uuid, workflow_data, note):
        stored = await self.get_workflow(context, workflow_uuid)
        if stored is None:
            raise ValueError('Workflow not found')
        # The caller holds the workflow write lock. Check before recording
        # history, changing the graph or reconciling any scheduled triggers.
        expected = workflow_data.get('config_revision')
        if expected is not None and expected != stored.get('config_revision'):
            raise ApplicationAPIException(
                ApplicationAPIError('config_conflict', 'Workflow changed. Reload before saving again.', 409)
            )
        if isinstance(workflow_data.get('graph'), dict):
            # A graph read with masked secrets keeps its webhook address when sent back.
            workflow_data = {**workflow_data, 'graph': keep_secrets(workflow_data['graph'], stored['graph'])}
        values = self.definition_values(workflow_data)
        if 'graph' in values:
            self.check_masked(values['graph'])
            self.check_grants(context, stored['graph'], values['graph'])
            from ....workflow.delegation import approve

            values['delegation_approval'] = await approve(self.ap, context, values['graph'])
        retired = _check_once_times(values, stored)
        if values:
            if {'graph', 'name', 'timezone'} & set(values):
                # Workflows saved before version history get their current definition kept first.
                await self._save_version(context, workflow_uuid)
            model = persistence_workflow.Workflow
            # Scheduled messages pin the timestamp returned by workflow.list.
            # Under the write lock, advance it even when SQLite's clock repeats.
            previous = datetime.fromisoformat(stored['updated_at'])
            updated_at = max(_utcnow(), previous + timedelta(microseconds=1))
            await self.ap.persistence_mgr.execute_async(
                scope_statement(sqlalchemy.update(model).where(model.uuid == workflow_uuid), model, context).values(
                    **values, config_revision=uuid.uuid4().hex, updated_at=updated_at
                )
            )
            if {'graph', 'name', 'timezone'} & set(values):
                await self._save_version(context, workflow_uuid, note=note)
        return stored, values, retired

    # Version history

    async def _save_version(self, context, workflow_uuid, *, note=None) -> int | None:
        """Keep the saved definition as a new version unless it equals the latest one."""
        stored = await self.get_workflow(context, workflow_uuid)
        if stored is None:
            return None
        model = persistence_workflow.WorkflowVersion
        db = self.ap.persistence_mgr.execute_async
        latest = (
            await db(
                scope_statement(
                    sqlalchemy.select(model.version, model.name, model.graph, model.timezone)
                    .where(model.workflow_uuid == workflow_uuid)
                    .order_by(model.version.desc())
                    .limit(1),
                    model,
                    context,
                )
            )
        ).first()
        if latest is not None and (latest.name, latest.graph, latest.timezone) == (
            stored['name'],
            stored['graph'],
            stored['timezone'],
        ):
            return latest.version
        version = (latest.version if latest is not None else 0) + 1
        principal = getattr(context, 'principal', None)
        await db(
            sqlalchemy.insert(model).values(
                uuid=str(uuid.uuid4()),
                workspace_uuid=require_workspace_uuid(context),
                workflow_uuid=workflow_uuid,
                version=version,
                name=stored['name'],
                graph=stored['graph'],
                timezone=stored['timezone'],
                saved_by=str(principal.principal_type) if principal is not None else None,
                note=(note or '')[:255] or None,
            )
        )
        await db(
            scope_statement(
                sqlalchemy.delete(model).where(
                    model.workflow_uuid == workflow_uuid, model.version <= version - MAX_VERSIONS
                ),
                model,
                context,
            )
        )
        return version

    async def list_versions(self, context, workflow_uuid) -> list[dict]:
        model = persistence_workflow.WorkflowVersion
        rows = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(model).where(model.workflow_uuid == workflow_uuid).order_by(model.version.desc()),
                model,
                context,
            )
        )
        return [self._version(row) for row in rows.all()]

    async def get_version(self, context, workflow_uuid, version) -> dict | None:
        """One version with its graph; the graph still holds its secrets, callers mask it."""
        model = persistence_workflow.WorkflowVersion
        row = (
            await self.ap.persistence_mgr.execute_async(
                scope_statement(
                    sqlalchemy.select(model).where(model.workflow_uuid == workflow_uuid, model.version == version),
                    model,
                    context,
                )
            )
        ).first()
        return None if row is None else {**self._version(row), 'graph': row.graph}

    async def restore_version(self, context, workflow_uuid, version, *, expected_revision: str | None = None) -> None:
        found = await self.get_version(context, workflow_uuid, version)
        if found is None:
            raise ValueError('Version not found')
        await self.update_workflow(
            context,
            workflow_uuid,
            {
                'name': found['name'],
                'graph': found['graph'],
                'timezone': found['timezone'],
                'config_revision': expected_revision,
            },
            note=f'restore:{version}',
        )

    @staticmethod
    def _version(row) -> dict:
        nodes = (row.graph or {}).get('nodes') if isinstance(row.graph, dict) else None
        return {
            'version': row.version,
            'name': row.name,
            'timezone': row.timezone,
            'saved_by': row.saved_by,
            'note': row.note,
            'step_count': len(nodes) if isinstance(nodes, list) else 0,
            'created_at': row.created_at.isoformat() + 'Z' if row.created_at else None,
        }

    async def execution_context_for_workspace(self, workspace_uuid: str) -> ExecutionContext:
        """Build an ``ExecutionContext`` for background/scheduled workflow execution."""
        import inspect

        service = getattr(self.ap, 'workspace_service', None)
        binding = None
        if service is not None:
            getter = getattr(service, 'get_execution_binding', None)
            if callable(getter):
                binding = getter(workspace_uuid)
                binding = await binding if inspect.isawaitable(binding) else binding
            if binding is None and callable(getattr(service, 'get_local_execution_binding', None)):
                binding = service.get_local_execution_binding()
                binding = await binding if inspect.isawaitable(binding) else binding
        instance_uuid = str(getattr(binding, 'instance_uuid', None) or getattr(self.ap, 'instance_uuid', '') or 'local')
        generation = int(
            getattr(binding, 'placement_generation', None) or getattr(self.ap, 'placement_generation', 1) or 1
        )
        return ExecutionContext(
            instance_uuid=instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=generation,
            trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
        )

    async def reconcile_all_schedules(self) -> int:
        """Project the schedule triggers of every workflow on this instance.

        Run once at startup: workflows saved before scheduled tasks existed (or
        while the scheduler was unavailable) would otherwise never fire until
        their next edit. Reconciliation is idempotent and keeps future
        occurrences of unchanged schedules.
        """
        scheduler_mgr = getattr(self.ap, 'scheduler_mgr', None)
        service = getattr(self.ap, 'workspace_service', None)
        if getattr(scheduler_mgr, 'repository', None) is None or service is None:
            return 0
        model = persistence_workflow.Workflow
        count = 0
        for binding in await service.list_active_execution_bindings():
            workspace_uuid = binding.workspace_uuid
            context = await self.execution_context_for_workspace(workspace_uuid)
            # Startup has no request scope, which Cloud persistence requires.
            async with scheduler_mgr.repository.execution_scope(workspace_uuid):
                rows = await self.ap.persistence_mgr.execute_async(
                    scope_statement(sqlalchemy.select(model), model, context)
                )
            for row in rows.all():
                try:
                    await self._reconcile_schedules(workspace_uuid, row.uuid, self._serialize(row))
                    count += 1
                except Exception as exc:  # one bad workflow must not stop the others
                    self.ap.logger.warning(
                        f'Projecting schedules of workflow {row.uuid} failed: {type(exc).__name__}: {exc}'
                    )
        return count

    async def _reconcile_schedules(self, workspace_uuid: str, workflow_uuid: str, workflow: dict | None) -> None:
        scheduler_mgr = getattr(self.ap, 'scheduler_mgr', None)
        repository = getattr(scheduler_mgr, 'repository', None) if scheduler_mgr is not None else None
        if repository is None:
            return
        from ....persistence.repositories.schedule import WorkflowProjectionSuperseded
        from ....schedule.reconciler import WorkflowScheduleReconciler

        nodes: list[dict] = []
        if workflow is not None:
            timezone_name = str(workflow.get('timezone') or 'UTC')
            workflow_name = str(workflow.get('name') or 'Workflow')
            schedules = triggers_of(workflow, 'schedule')
            graph = workflow.get('graph') if isinstance(workflow.get('graph'), dict) else {}
            start_names = {
                node.get('id'): str(node.get('name') or '').strip()
                for node in graph.get('nodes') or []
                if isinstance(node, dict)
            }
            for index, trigger in enumerate(schedules):
                step_id = str(trigger.get('start') or f'schedule-{index}').strip()
                # One schedule start: the workflow name says it all. Several:
                # tell them apart by the start's own name, never its id.
                label = start_names.get(step_id) or f'#{index + 1}'
                node: dict = {
                    'start_step_id': step_id,
                    'name': workflow_name if len(schedules) == 1 else f'{workflow_name} · {label}',
                    'timezone': timezone_name,
                    'action_spec': {
                        'type': 'workflow',
                        'workflow_uuid': workflow_uuid,
                        'start_step_id': step_id,
                        'bot_uuid': trigger.get('bot_uuid'),
                        'targets': list(trigger.get('targets') or []),
                    },
                }
                if trigger.get('run_at'):
                    node['schedule_type'] = 'once'
                    node['run_at'] = run_at_instant(trigger['run_at'], timezone_name)
                elif trigger.get('every'):
                    every = int(trigger['every'])
                    cron = every_as_cron(every)
                    if cron is not None:
                        node['schedule_type'] = 'cron'
                        node['cron_expression'] = cron
                    else:
                        # Not expressible as cron: keep the occurrences on the
                        # same minute-of-day grid the trigger always used.
                        node['schedule_type'] = 'interval'
                        node['interval_seconds'] = every * 60
                        node['next_run_at'] = next_every_slot(every, timezone_name)
                else:
                    node['schedule_type'] = 'cron'
                    node['cron_expression'] = str(trigger['cron'])
                nodes.append(node)
        if workflow is not None and workflow.get('config_revision') is not None:
            repository = repository.for_workflow_revision(workflow_uuid, workflow['config_revision'])
        try:
            await WorkflowScheduleReconciler(repository).reconcile_workflow(workspace_uuid, workflow_uuid, nodes)
        except WorkflowProjectionSuperseded:
            # The winning save (or deletion) reconciles the full set of starts.
            return

    @staticmethod
    def check_masked(graph):
        leftovers = masked_leftovers(graph)
        if leftovers:
            raise ValueError(f'Steps hold a masked secret that was never set: {", ".join(map(str, leftovers))}')

    def check_grants(self, context, stored, graph):
        """Adding a Workspace operation to a workflow takes the permission that operation needs."""
        from ...application.tool_grants import validate_grant_change

        if graph is not None and 'share_sandbox' in graph:
            if type(graph['share_sandbox']) is not bool:
                raise ValueError('share_sandbox must be a boolean')
            if graph['share_sandbox'] and (stored or {}).get('share_sandbox') is not True:
                require_permission(context, Permission.RUNTIME_OPERATE)
        wanted = access.workspace_operations(graph)
        if wanted:
            validate_grant_change(self.ap, context, access.workspace_operations(stored), wanted)

    async def bound_bots(self, context: TenantContext, workflow_uuid: str) -> list[str]:
        """Names of the bots that route events to the workflow."""
        result = await self.ap.persistence_mgr.execute_async(scope_statement(sqlalchemy.select(Bot), Bot, context))
        return [
            bot.name
            for bot in result.all()
            if any(
                binding.get('target_type') == 'workflow' and binding.get('target_uuid') == workflow_uuid
                for binding in (bot.event_bindings or [])
            )
            or any(item.get('processor_uuid') == workflow_uuid for item in (bot.plugin_processors or []))
        ]

    async def in_use(self, context: TenantContext, workflow: dict) -> bool:
        """Whether the workflow runs on its own: a bot routes to it, or it has a schedule or webhook start."""
        if triggers_of(workflow, 'schedule') or triggers_of(workflow, 'webhook'):
            return True
        return bool(await self.bound_bots(context, workflow['uuid']))

    async def delete_workflow(self, context: TenantContext, workflow_uuid: str) -> None:
        for name in await self.bound_bots(context, workflow_uuid):
            raise ValueError(f'Workflow is referenced by bot {name}')
        executions = scope_statement(
            sqlalchemy.select(persistence_workflow.WorkflowExecution.uuid).where(
                persistence_workflow.WorkflowExecution.workflow_uuid == workflow_uuid
            ),
            persistence_workflow.WorkflowExecution,
            context,
        )
        node_model = persistence_workflow.WorkflowExecutionStep
        await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.delete(node_model).where(node_model.execution_uuid.in_(executions)), node_model, context
            )
        )
        for model in (
            persistence_workflow.WorkflowMemory,
            persistence_workflow.WorkflowExecution,
            persistence_workflow.WorkflowVersion,
        ):
            await self.ap.persistence_mgr.execute_async(
                scope_statement(sqlalchemy.delete(model).where(model.workflow_uuid == workflow_uuid), model, context)
            )
        model = persistence_workflow.Workflow
        await self.ap.persistence_mgr.execute_async(
            scope_statement(sqlalchemy.delete(model).where(model.uuid == workflow_uuid), model, context)
        )
        workflow_usage.workflow_saved(self.ap, context, require_workspace_uuid(context), 'delete', None, None)
        await self._reconcile_schedules(require_workspace_uuid(context), workflow_uuid, None)

    async def copy_workflow(self, context: TenantContext, workflow_uuid: str) -> str:
        original = await self.get_workflow(context, workflow_uuid)
        if original is None:
            raise ValueError(f'Workflow {workflow_uuid} not found')
        return await self._create(
            context,
            {
                'name': f'{original["name"]} (Copy)',
                'description': original.get('description', ''),
                'emoji': original.get('emoji'),
                'graph': without_secrets(original['graph']),
                'timezone': original['timezone'],
            },
            'copy',
        )

    async def authorize_assignment(self, execution, policy):
        from ....workflow.delegation import authorize

        return await authorize(self.ap, execution, policy)

    async def validate_graph(self, context, graph):
        nodes = graph.get('nodes', []) if isinstance(graph, dict) else []
        nodes = [node for node in nodes if isinstance(node, dict)] if isinstance(nodes, list) else []
        model_ids = set()
        kinds = {node.get('type') for node in nodes}
        for model, used_by in (
            (LLMModel, {'llm', 'classify', 'extract'}),
            (TTSModel, {'tts'}),
            (ASRModel, {'asr'}),
        ):
            if kinds & used_by:
                model_ids.update(
                    (
                        await self.ap.persistence_mgr.execute_async(
                            scope_statement(sqlalchemy.select(model.uuid), model, context)
                        )
                    ).scalars()
                )
        targets = set()
        if any(node.get('type') in ('handoff', 'call', 'dispatch_agent') for node in nodes):
            for kind, model in (
                ('agent', Agent),
                ('chat', LegacyPipeline),
                ('workflow', persistence_workflow.Workflow),
            ):
                ids = await self.ap.persistence_mgr.execute_async(
                    scope_statement(sqlalchemy.select(model.uuid), model, context)
                )
                targets.update((kind, ident) for ident in ids.scalars())
            events = await self.ap.persistence_mgr.execute_async(
                scope_statement(sqlalchemy.select(Agent.uuid).where(Agent.kind == 'event_processor'), Agent, context)
            )
            targets.update(('event_processor', ident) for ident in events.scalars())
        issues = validate(graph, models=model_ids, targets=targets)
        available = {item['id'] for item in step_operations(self.ap)} if 'operation' in kinds else set()
        for node in nodes:
            if node.get('type') == 'code' and not self._box_available():
                issues.append(
                    {'node_id': node.get('id'), 'field': 'type', 'code': 'box_unavailable', 'severity': 'error'}
                )
            if node.get('type') == 'operation' and isinstance(node.get('config'), dict):
                name = node['config'].get('operation')
                if name and name not in available:
                    issues.append(
                        {
                            'node_id': node.get('id'),
                            'field': 'operation',
                            'code': 'operation_not_found',
                            'severity': 'error',
                        }
                    )
            if node.get('type') not in BASIC_STEPS:
                issues.append(
                    {'node_id': node.get('id'), 'field': 'type', 'code': 'unsupported_type', 'severity': 'error'}
                )
        return issues

    async def workflow_response(self, context, workflow_uuid):
        workflow = await self.get_workflow(context, workflow_uuid)
        if workflow is None:
            raise ValueError('Workflow not found')
        return {'workflow': workflow, 'issues': await self.validate_graph(context, workflow['graph'])}

    async def _recent_history(self, context, workflow_uuid, session_id):
        executions = persistence_workflow.WorkflowExecution
        steps = persistence_workflow.WorkflowExecutionStep
        db = self.ap.persistence_mgr.execute_async
        recent = (
            await db(
                scope_statement(
                    sqlalchemy.select(executions.uuid, executions.input_text).where(
                        executions.workflow_uuid == workflow_uuid,
                        executions.session_id == session_id,
                        executions.bot_uuid == context.bot_uuid,
                        executions.status == 'completed',
                        executions.trigger != 'test',
                    ),
                    executions,
                    context,
                )
                .order_by(executions.started_at.desc(), executions.uuid.desc())
                .limit(10)
            )
        ).all()
        replies = {}
        if recent:
            rows = await db(
                scope_statement(
                    sqlalchemy.select(steps.execution_uuid, steps.inputs).where(
                        steps.execution_uuid.in_([row.uuid for row in recent]),
                        steps.node_type == 'reply',
                        steps.status == 'completed',
                    ),
                    steps,
                    context,
                ).order_by(steps.seq)
            )
            for row in rows:
                config = json.loads(row.inputs)
                replies[row.execution_uuid] = ''.join(
                    part.get('text', '') for part in config.get('content', []) if part.get('type') == 'text'
                ) or config.get('text', '')
        history = []
        for row in reversed(recent):
            history.append({'role': 'user', 'content': row.input_text})
            if replies.get(row.uuid):
                history.append({'role': 'assistant', 'content': replies[row.uuid]})
        return history

    async def execute_workflow(self, execution_context, workflow_uuid, **kwargs):
        """Run a workflow. Messages of one person in one chat run one after another."""
        runtime = kwargs.get('runtime')
        user, session = kwargs.get('user_id'), kwargs.get('session_id')
        if not user or not session or getattr(runtime, 'test', False) or getattr(runtime, 'depth', 0):
            return await self._execute_traced(execution_context, workflow_uuid, **kwargs)
        key = (workflow_uuid, execution_context.bot_uuid, session, user)
        # Nobody holds an idle lock, so it goes away by itself.
        lock = self._queues.get(key)
        if lock is None:
            lock = self._queues[key] = asyncio.Lock()

        held = True

        @contextlib.asynccontextmanager
        async def pause():
            nonlocal held
            held = False
            lock.release()
            try:
                yield
            finally:
                await lock.acquire()
                held = True

        await lock.acquire()
        try:
            if runtime is not None:
                runtime.pause = pause
            return await self._execute_traced(execution_context, workflow_uuid, **kwargs)
        finally:
            if held:
                lock.release()

    async def _execute_traced(self, execution_context, workflow_uuid, **kwargs):
        """Run a workflow as one Runner step of its execution chain.

        A bot event already owns a chain. Schedules, webhooks and test runs have
        none, so the run opens one at the virtual event it stands for.
        """
        trigger = kwargs.get('trigger_type')
        test = trigger == 'test' or getattr(kwargs.get('runtime'), 'test', False)
        principal = getattr(execution_context, 'trigger_principal', None)
        if test:
            by_api_key = getattr(principal, 'principal_type', None) == PrincipalType.API_KEY
            origin = 'api' if by_api_key else 'webui'
        else:
            origin = 'api' if trigger == 'webhook' else 'platform'
        execution_uuid = str(uuid.uuid4())
        runtime = kwargs.get('runtime')
        if getattr(runtime, 'resume', None):
            execution_uuid = runtime.resume[1]['execution']
        failure = None
        with execution_ingress(
            self.ap,
            'completed',
            execution_context,
            execution_uuid,
            debug=test,
            origin=origin,
            synthetic_event={'schedule': 'schedule.triggered', 'webhook': 'webhook.received'}.get(
                trigger, 'message.received'
            ),
        ) as binding:
            if binding.created and not test and getattr(execution_context, 'bot_uuid', None):
                binding.state.adapter = getattr(kwargs.get('message_context'), 'platform', '') or ''
            with stage_scope() as node:
                outcome, error = 'success', ''
                try:
                    return await self._execute(
                        execution_context, workflow_uuid, execution_uuid=execution_uuid, **kwargs
                    )
                except WorkflowExecutionFailedError as exc:
                    # Raised again outside the chain: the message is the whole
                    # reason and its secrets are already hidden.
                    outcome, error, failure = 'failed', exc.message, exc
                except BaseException as exc:
                    outcome = 'cancelled' if is_cancellation(exc) else 'failed'
                    error = describe_exception(exc)
                    raise
                finally:
                    record_execution(
                        self.ap,
                        execution_context,
                        family='runner',
                        operation='execute',
                        mode='workflow',
                        runner='workflow',
                        outcome=outcome,
                        synthetic=test,
                        error=error,
                        node=node,
                    )
        raise failure

    async def _externalize_message_chain(self, workspace: str, chain):
        """Move inline images of the trigger message into the media cache.

        Persistent storage (the default) publishes media under a Workspace
        scope. Self-hosted message handling runs without one, so bind the
        run's Workspace here; Cloud already holds the same scope and nests.
        """
        tenant_scope = getattr(self.ap.persistence_mgr, 'tenant_scope', None)
        scope = tenant_scope(workspace) if callable(tenant_scope) else contextlib.nullcontext()
        async with scope:
            return await self.ap.storage_mgr.media_cache.externalize_chain_dump(chain)

    def _shared_workflow_caller(self, parent, message_context):
        """Run a nested message workflow when the scheduled parent has no bot dispatcher."""

        async def call(kind, target, text, deliver):
            if kind != 'workflow':
                raise ValueError('This processor cannot be called here')
            child = WorkflowRuntime(
                parent.execution_context,
                depth=parent.depth + 1,
                sandbox_scope=parent.sandbox_scope,
                test=parent.test,
                simulate=parent.simulate,
            )
            await self.execute_workflow(
                parent.execution_context,
                target,
                trigger_type='workflow',
                session_id=parent.session_id,
                message_context=message_context.model_copy(update={'message_content': text}),
                runtime=child,
            )
            if deliver:
                for reply in child.replies:
                    reason = await parent.reply(reply)
                    if reason:
                        raise ValueError(reason)
            return {'text': '\n'.join(filter(None, map(plain_text, child.replies)))}

        return call

    async def _execute(
        self,
        execution_context,
        workflow_uuid,
        *,
        execution_uuid,
        trigger_type,
        message_context,
        session_id,
        runtime=None,
        graph=None,
        trigger_data=None,
        user_id=None,
        start=None,
    ):
        workspace = require_workspace_uuid(execution_context)
        workflow = await self.get_workflow(execution_context, workflow_uuid)
        if workflow is None:
            raise ValueError('Workflow not found')
        saved = graph is None
        graph = workflow['graph'] if saved else upgrade_graph(graph)
        triggers = derive_triggers(graph)
        # Long enough not to blank out ordinary words.
        secrets = [value for value in secret_settings(graph).values() if len(value) >= 4]
        runtime = runtime or WorkflowRuntime(execution_context)
        durable = (
            saved
            and trigger_type == 'message'
            and not runtime.test
            and not runtime.simulate
            and not runtime.depth
            and runtime.source_bot is not None
            and any(node.get('type') == 'dispatch_agent' for node in graph['nodes'])
        )
        if durable:
            start = start or self._start_of(graph, triggers, trigger_type, 'message.received')
            path = reachable(graph, [start])
            durable = any(n['type'] == 'dispatch_agent' and n['id'] in path for n in graph['nodes'])
            if durable and not runtime.resume:
                execution_uuid = checkpoint.identity(runtime, workflow_uuid)
        if not durable and runtime.resume:
            raise PermissionError('Workflow is no longer resumable')
        owned = runtime.prepare_sandbox(workspace, execution_uuid, share=graph.get('share_sandbox') is True)
        runtime.session_id = session_id
        runtime.user_id = str(user_id or '')
        runtime.workflow_uuid = workflow_uuid
        runtime.workflow_name = workflow.get('name') or ''
        runtime.run_id = execution_uuid
        if runtime.sandbox_scope is not None and runtime.call is None:
            if trigger_type == 'workflow':
                starts = [t['start'] for t in triggers if t.get('type') == 'message']
                if len(starts) != 1:
                    raise ValueError('The called workflow requires a single message start')
                start = starts[0]
            runtime.call = self._shared_workflow_caller(runtime, message_context)
        runtime.failures = {}
        runtime.operations = access.workspace_operations(graph)
        bind(self.ap, runtime)
        if runtime.platform_session is not None:
            # A called workflow shares the event, not the identity of its caller.
            runtime.platform_session = {
                **runtime.platform_session,
                'authorization': {
                    **runtime.platform_session['authorization'],
                    'processor_id': workflow_uuid,
                    'workspace_id': workspace,
                    'conversation_id': session_id,
                },
            }
        message = {
            key: getattr(message_context, key)
            for key in ('sender_id', 'sender_name', 'group_id', 'platform', 'is_group')
        }
        event_data = (
            trigger_data
            if trigger_type == 'event'
            else (trigger_data or {}).get('event') or {}
            if trigger_type == 'test'
            else {}
        )
        message.update(
            text=message_context.message_content,
            chat_type='group' if message_context.is_group else 'private',
            chat_id=message_context.conversation_id or message_context.sender_id or '',
            message_id=message_context.message_id or '',
            trigger='event' if event_data else trigger_type if trigger_type not in ('test', 'workflow') else 'message',
            bot_uuid=execution_context.bot_uuid or '',
            args=(trigger_data or {}).get('args', {}) if trigger_type in ('command', 'test') else {},
            payload=(trigger_data or {}).get('payload', {}) if trigger_type in ('webhook', 'test') else {},
            target=(trigger_data or {}).get('target', {}) if trigger_type in ('schedule', 'test') else {},
            event=event_data,
            event_type=event_data.get('type', ''),
            images=[],
            voice=None,
        )
        chain = (trigger_data or {}).get('message_chain', [])
        if chain:
            chain = await self._externalize_message_chain(workspace, chain)
            message['images'] = [part['url'] for part in chain if part.get('type') == 'Image' and part.get('url')]
            message['voice'] = next(
                (part['url'] for part in chain if part.get('type') == 'Voice' and part.get('url')), None
            )
        model = persistence_workflow.WorkflowExecution
        db = self.ap.persistence_mgr.execute_async
        values = dict(
            uuid=execution_uuid,
            workflow_uuid=workflow_uuid,
            workspace_uuid=workspace,
            trigger=trigger_type,
            bot_uuid=execution_context.bot_uuid,
            session_id=session_id,
            input_text=message['text'],
            status='running',
            started_at=_utcnow(),
        )
        keeper = None
        if durable:
            record = runtime.checkpoint = checkpoint.Checkpoint(self.ap, runtime, workflow, secrets)
            if not await record.start(values):
                runtime.duplicate = True
                return execution_uuid, runtime
            keeper = asyncio.create_task(record.heartbeat(), name='workflow-lease')
        else:
            await db(sqlalchemy.insert(model).values(**values))
        records = []
        started = time.monotonic()
        _notify_inflight(workspace)
        cancellation = None
        error = None
        steps = []
        try:
            issues = await self.validate_graph(execution_context, graph)
            start = start or self._start_of(graph, triggers, trigger_type, message['event_type'])
            if start is not None and start not in {node.get('id') for node in graph['nodes']}:
                raise ValueError('Start step not found')
            error = blocking_issue(graph, issues, start)
            if not error:
                memory = RunMemory(
                    self.ap.persistence_mgr,
                    workspace,
                    workflow_uuid,
                    message['platform'],
                    message['sender_id'],
                    message['group_id'],
                    test=runtime.test,
                    bot_uuid=execution_context.bot_uuid or '',
                    session_id=session_id,
                    initial=runtime.memory,
                )
                await memory.load()
                runtime.memory = memory.values
                runtime.state = memory

                async def save_memory(scope, items, expires_at=None):
                    result = await access.invoke(
                        self.ap,
                        runtime,
                        'state_update',
                        {
                            'scope': scope,
                            'items': items,
                            'expires_at': expires_at.isoformat() if expires_at else None,
                        },
                    )
                    return result['values']

                async def mark_wait():
                    await db(
                        sqlalchemy.update(model)
                        .where(model.workspace_uuid == workspace, model.uuid == execution_uuid)
                        .values(last_wait_at=_utcnow())
                    )

                steps, error = await execute_flow(
                    graph,
                    message,
                    ap=self.ap,
                    runtime=runtime,
                    memory=memory.values,
                    save_memory=save_memory,
                    history=await self._recent_history(execution_context, workflow_uuid, session_id)
                    if not runtime.test
                    and any(
                        node['type'] == 'llm' and node['config'].get('use_history', True) for node in graph['nodes']
                    )
                    else [],
                    models=None,
                    targets=None,
                    issues=issues,
                    start=start,
                    on_wait=mark_wait,
                    local_zone=ZoneInfo(workflow['timezone']),
                    words=YES_NO[await get_workspace_language(self.ap, workspace)],
                )
                for step in steps:
                    row = checkpoint.step_record(step, workspace, execution_uuid, secrets)
                    if durable:
                        records.append(row)
                    else:
                        await db(sqlalchemy.insert(persistence_workflow.WorkflowExecutionStep).values(**row))
                if runtime.handoff and runtime.depth >= 8:
                    raise ValueError('Workflow handoff depth exceeds 8')
                if runtime.handoff:
                    handoff = runtime.handoff
                    model_type = {
                        'chat': LegacyPipeline,
                        'workflow': persistence_workflow.Workflow,
                        'agent': Agent,
                    }.get(handoff['target_type'])
                    if model_type is None:
                        raise ValueError('Unsupported handoff target')
                    name = (
                        await db(
                            scope_statement(
                                sqlalchemy.select(model_type.name).where(model_type.uuid == handoff['target_uuid']),
                                model_type,
                                execution_context,
                            )
                        )
                    ).scalar_one_or_none()
                    if name is None:
                        raise ValueError('Handoff target not found')
                    handoff['name'] = name
                    if runtime.dispatch is not None:
                        await runtime.dispatch(handoff)
                    elif runtime.sandbox_scope is not None and handoff['target_type'] in ('agent', 'workflow'):
                        # Bot-less scheduled runs collect replies through the same authorized call as a step.
                        await access.invoke(
                            self.ap,
                            runtime,
                            'run_processor',
                            {
                                'target_type': handoff['target_type'],
                                'target_uuid': handoff['target_uuid'],
                                'text': handoff.get('text') or message['text'],
                                'deliver': True,
                                'step_id': 'handoff',
                            },
                            message=message,
                        )
        except asyncio.CancelledError as exc:
            cancellation = exc
            error = 'Workflow cancelled'
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        finally:
            if owned is not None and owned.receipt is not None:
                try:
                    await self.ap.box_service.release_ephemeral_sandbox(execution_context, owned)
                except asyncio.CancelledError as exc:
                    cancellation = exc
                    error = 'Workflow cancelled'
        final = dict(
            status='failed' if error else 'completed',
            error=hide(error, secrets),
            handoff=runtime.handoff,
            finished_at=_utcnow(),
        )
        if keeper is not None:
            keeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await keeper
            await record.finish(final, records)
        else:
            await db(
                scope_statement(
                    sqlalchemy.update(model).where(model.uuid == execution_uuid), model, execution_context
                ).values(**final)
            )
        _notify_inflight(workspace)
        self._observe_run(
            execution_context,
            workflow_uuid,
            execution_uuid,
            trigger_type,
            steps,
            hide(error, secrets) if error else None,
            time.monotonic() - started,
            graph=graph,
            runtime=runtime,
        )
        if cancellation is not None:
            raise cancellation
        if error:
            raise WorkflowExecutionFailedError(execution_uuid, hide(error, secrets))
        if trigger_type == 'schedule' and not execution_context.bot_uuid:
            runtime.step_count = len(steps)
            runtime.step_summaries = [
                {'name': str(step['node_name'])[:100], 'type': step['node_type'], 'state': step['status']}
                for step in steps[:32]
            ]
        return execution_uuid, runtime

    async def fail_stale_runs(self, context) -> int:
        """Mark runs as failed that outlived any wait a run can have (24 h) plus its own time."""
        model = persistence_workflow.WorkflowExecution
        cutoff = _utcnow() - timedelta(hours=25)
        workspace = require_workspace_uuid(context)
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.cleanup') as uow:
            result = await uow.execute(
                sqlalchemy.update(model)
                .where(
                    model.workspace_uuid == workspace,
                    model.status == 'running',
                    sqlalchemy.func.coalesce(model.last_wait_at, model.started_at) < cutoff,
                    sqlalchemy.or_(model.lease_until.is_(None), model.lease_until <= _utcnow()),
                )
                .values(
                    status='failed',
                    error='The run stopped with its LangBot process',
                    finished_at=_utcnow(),
                    continuation=None,
                    lease_token=None,
                    lease_until=None,
                )
            )
        return int(getattr(result, 'rowcount', 0) or 0)

    def _observe_run(
        self, context, workflow_uuid, execution_uuid, trigger_type, steps, error, seconds, *, graph=None, runtime=None
    ):
        """Log a finished run and count it for telemetry; never raises."""
        try:
            outcome = 'failed' if error else 'ok'
            log = self.ap.logger.warning if error else self.ap.logger.info
            log(
                f'workflow_run run_id={execution_uuid} workflow={workflow_uuid} trigger={trigger_type} '
                f'outcome={outcome} steps={len(steps)} duration_ms={round(seconds * 1000)}'
                + (f' error={error[:300]}' if error else '')
            )
            workspace = require_workspace_uuid(context)
            workflow_usage.workflow_run(
                self.ap,
                workspace,
                graph,
                trigger_type,
                steps,
                getattr(runtime, 'failures', {}),
                error=error,
                seconds=seconds,
                test=trigger_type == 'test' or getattr(runtime, 'test', False),
            )
            if trigger_type == 'test':
                return
            alert_service = getattr(self.ap, 'alert_service', None)
            if error and alert_service is not None:
                alert_service.observe_failure(
                    workspace,
                    'workflow_failures',
                    workflow_uuid,
                    error_type='workflow_run_failed',
                    error_message=error,
                )
        except Exception:
            pass

    @staticmethod
    def _start_of(graph, triggers, trigger_type, event_type):
        start = start_for_event(triggers, event_type or 'message.received')
        if start is not None:
            return start
        nodes = [
            node['id'] for node in graph.get('nodes', []) if isinstance(node, dict) and node.get('type') == 'start'
        ]
        if trigger_type in ('test', 'workflow') and len(nodes) == 1:
            return nodes[0]
        if len(nodes) <= 1:
            # An unusable single start is reported by validation.
            return None
        raise ValueError('This workflow has no start for this event')

    def get_operations(self, context=None):
        return step_operations(self.ap, context)

    async def get_node_types(self):
        return [
            {
                'type': kind,
                **CATALOG[kind],
                **(
                    {'available': False, 'reason': 'box_unavailable'}
                    if kind == 'code' and not self._box_available()
                    else {'available': True}
                ),
            }
            for kind in BASIC_STEPS
        ]

    def _box_available(self):
        return bool(getattr(getattr(self.ap, 'box_service', None), 'available', False))

    def _serialize_execution(self, row, model=persistence_workflow.WorkflowExecution):
        data = self.ap.persistence_mgr.serialize_model(model, row, masked_columns=['workspace_uuid'])
        for key in ('continuation', 'lease_token', 'lease_until'):
            data.pop(key, None)
        data['duration_ms'] = (
            round((row.finished_at - row.started_at).total_seconds() * 1000) if row.finished_at else None
        )
        if model is persistence_workflow.WorkflowExecutionStep:
            for key in ('inputs', 'outputs'):
                data[key] = json.loads(data[key])
        return data

    async def get_executions(
        self,
        context: TenantContext,
        workflow_uuid: str,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> dict:
        model = persistence_workflow.WorkflowExecution
        filters = [model.workflow_uuid == workflow_uuid]
        if status:
            filters.append(model.status == status)

        count = await self.ap.persistence_mgr.execute_async(
            scope_statement(sqlalchemy.select(sqlalchemy.func.count(model.uuid)).where(*filters), model, context)
        )
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(sqlalchemy.select(model).where(*filters), model, context)
            .order_by(model.started_at.desc(), model.uuid.desc())
            .limit(limit)
            .offset(offset)
        )
        return {
            'executions': [self._serialize_execution(row) for row in result.all()],
            'total': count.scalar() or 0,
        }

    async def get_execution(self, context: TenantContext, workflow_uuid: str, execution_uuid: str) -> dict | None:
        model = persistence_workflow.WorkflowExecution
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(model).where(model.uuid == execution_uuid, model.workflow_uuid == workflow_uuid),
                model,
                context,
            )
        )
        row = result.first()
        if row is None:
            return None
        data = self._serialize_execution(row)

        node_model = persistence_workflow.WorkflowExecutionStep
        node_rows = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(node_model).where(node_model.execution_uuid == execution_uuid), node_model, context
            ).order_by(node_model.seq.asc())
        )
        data['steps'] = [self._serialize_execution(item, node_model) for item in node_rows.all()]
        return data
