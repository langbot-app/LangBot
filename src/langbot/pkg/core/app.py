from __future__ import annotations

import logging
import asyncio
import contextlib
import traceback
import os
import datetime
from typing import TYPE_CHECKING

from ..platform import botmgr as im_mgr
from ..platform.webhook_pusher import WebhookPusher
from ..provider.session import sessionmgr as llm_session_mgr
from ..provider.modelmgr import modelmgr as llm_model_mgr
from ..box import service as box_service_module

from langbot.pkg.provider.tools import toolmgr as llm_tool_mgr
from ..config import manager as config_mgr
from ..command import cmdmgr
from ..plugin import connector as plugin_connector
from ..pipeline import pool
from ..pipeline import controller, pipelinemgr
from ..pipeline import aggregator as message_aggregator
from ..message_policy import manager as message_policy_manager
from ..utils import version as version_mgr, proxy as proxy_mgr, httpclient
from ..persistence import mgr as persistencemgr
from ..persistence import replica_coordination
from ..api.http.controller import main as http_controller
from ..api.http.service import user as user_service
from ..api.http.service import space as space_service
from ..api.http.service import totp as totp_service
from ..api.http.service import model as model_service
from ..api.http.service import provider as provider_service
from ..api.http.service import pipeline as pipeline_service
from ..api.http.service import workflow as workflow_service
from ..api.http.service import agent as agent_service
from ..api.http.service import bot as bot_service
from ..api.http.service import knowledge as knowledge_service
from ..api.http.service import mcp as mcp_service
from ..api.http.service import apikey as apikey_service
from ..api.http.service import webhook as webhook_service
from ..api.http.service import monitoring as monitoring_service
from ..operation_trace import service as workspace_settings_service
from ..api.http.service import skill as skill_service
from ..api.http.service import maintenance as maintenance_service
from ..discover import engine as discover_engine
from ..storage import mgr as storagemgr
from ..utils import bounded_executor, event_loop_monitor, gc_maintenance, logcache
from ..persistence.repositories.schedule import SchedulerRepository
from ..schedule.engine import SchedulerEngine
from . import taskmgr
from . import entities as core_entities
from ..rag.knowledge import kbmgr as rag_mgr
from ..rag.service import RAGRuntimeService
from ..vector import mgr as vectordb_mgr
from ..skill import repository as skill_repository
from ..telemetry import telemetry as telemetry_module
from ..survey import manager as survey_module
from ..skill import manager as skill_mgr
from ..workspace import service as workspace_service_module
from ..workspace import collaboration as workspace_collaboration_module
from ..workspace import invitation_delivery as invitation_delivery_module
from ..notification import email as email_notification_module
from ..alerts import service as alert_service_module
from ..cloud import bootstrap as cloud_bootstrap_module
from ..cloud import launch as cloud_launch_module
from ..cloud import sandbox_config as cloud_sandbox_config_module
from ..cloud import support_admin as cloud_support_admin_module
from ..cloud import directory_projection as cloud_directory_projection_module
from ..cloud import entitlements as cloud_entitlements_module
from ..cloud import model_catalog as cloud_model_catalog_module
from ..cloud import owner_contacts as cloud_owner_contacts_module
from ..api.http.context import ExecutionContext, PrincipalContext, PrincipalType
from ..api.application import ApplicationAPI

if TYPE_CHECKING:
    from ..telemetry.heartbeat import HeartbeatSource
    from ..workflow.scheduler import WorkflowScheduler
    from ..agent.runner import RunnerRegistry, AgentRunOrchestrator, RunnerDefaultConfigService
    from .startup_timing import StartupTimer


_HTTP_DRAIN_SECONDS = 3.0


class Application:
    """Runtime application object and context"""

    event_loop: asyncio.AbstractEventLoop = None

    startup_timer: StartupTimer | None = None

    # asyncio_tasks: list[asyncio.Task] = []
    task_mgr: taskmgr.AsyncTaskManager = None

    discover: discover_engine.ComponentDiscoveryEngine = None

    platform_mgr: im_mgr.PlatformManager = None

    webhook_pusher: WebhookPusher = None

    cmd_mgr: cmdmgr.CommandManager = None

    sess_mgr: llm_session_mgr.SessionManager = None

    model_mgr: llm_model_mgr.ModelManager = None

    rag_mgr: rag_mgr.RAGManager = None
    rag_runtime_service: RAGRuntimeService = None

    # TODO move to pipeline
    tool_mgr: llm_tool_mgr.ToolManager = None
    box_service: box_service_module.BoxService = None
    skill_repository: skill_repository.SkillRepository = None

    # ======= Config manager =======

    instance_config: config_mgr.ConfigManager = None

    instance_id: config_mgr.ConfigManager = None  # used to identify the instance

    # ======= Metadata config manager =======

    sensitive_meta: config_mgr.ConfigManager = None

    message_policy_meta: list[dict] = None
    pipeline_config_meta_ai: config_mgr.ConfigManager = None
    pipeline_config_meta_output: config_mgr.ConfigManager = None
    pipeline_config_meta_speech: config_mgr.ConfigManager = None

    # =========================

    plugin_connector: plugin_connector.PluginRuntimeConnector = None

    scheduler_mgr: SchedulerEngine = None

    query_pool: pool.QueryPool = None

    msg_aggregator: message_aggregator.MessageAggregator = None

    message_policy_mgr: message_policy_manager.MessagePolicyManager = None

    ctrl: controller.Controller = None

    pipeline_mgr: pipelinemgr.PipelineManager = None

    ver_mgr: version_mgr.VersionManager = None

    proxy_mgr: proxy_mgr.ProxyManager = None

    logger: logging.Logger = None

    persistence_mgr: persistencemgr.PersistenceManager = None

    replica_coordinator: replica_coordination.ReplicaCoordinator = None

    workspace_service: workspace_service_module.WorkspaceService = None

    workspace_collaboration_service: workspace_collaboration_module.WorkspaceCollaborationService = None

    invitation_delivery_service: invitation_delivery_module.InvitationDeliveryService = None

    email_service: email_notification_module.EmailService = None

    alert_service: alert_service_module.AlertService = None

    space_launch_service: cloud_launch_module.SpaceLaunchService = None

    support_admin_session_service: cloud_support_admin_module.SupportAdminSessionService = None

    deployment: cloud_bootstrap_module.OpenSourceDeployment | cloud_bootstrap_module.VerifiedCloudDeployment = None

    deployment_admission: cloud_bootstrap_module.DeploymentAdmissionGuard = None
    directory_projection_service: cloud_directory_projection_module.DirectoryProjectionService | None = None
    cloud_model_catalog_service: cloud_model_catalog_module.CloudModelCatalogSyncService | None = None
    cloud_sandbox_config_service: cloud_sandbox_config_module.CloudSandboxConfigSyncService | None = None
    cloud_usage_reporter: cloud_sandbox_config_module.CloudUsageReporter | None = None
    cloud_owner_languages: cloud_owner_contacts_module.OwnerLanguageProvider | None = None
    manifest_refresh_service: cloud_bootstrap_module.CloudManifestRefreshService | None = None

    entitlement_resolver: cloud_entitlements_module.EntitlementResolver | None = None

    vector_db_mgr: vectordb_mgr.VectorDBManager = None

    http_ctrl: http_controller.HTTPController = None

    log_cache: logcache.LogCache = None

    storage_mgr: storagemgr.StorageMgr = None
    artifact_service = None
    artifact_publication_service = None

    # ========= HTTP Services =========

    user_service: user_service.UserService = None
    totp_service: totp_service.TotpService = None

    space_service: space_service.SpaceService = None

    llm_model_service: model_service.LLMModelsService = None

    embedding_models_service: model_service.EmbeddingModelsService = None

    rerank_models_service: model_service.RerankModelsService = None

    asr_models_service: model_service.ASRModelsService = None

    tts_models_service: model_service.TTSModelsService = None

    provider_service: provider_service.ModelProviderService = None

    pipeline_service: pipeline_service.PipelineService = None

    application_api: ApplicationAPI = None

    agent_service: agent_service.AgentService = None

    schedule_service = None

    bot_service: bot_service.BotService = None

    knowledge_service: knowledge_service.KnowledgeService = None

    mcp_service: mcp_service.MCPService = None

    apikey_service: apikey_service.ApiKeyService = None

    webhook_service: webhook_service.WebhookService = None

    workflow_service: workflow_service.WorkflowService = None
    workflow_scheduler: WorkflowScheduler | None = None

    telemetry: telemetry_module.TelemetryManager = None

    survey: survey_module.SurveyManager = None

    monitoring_service: monitoring_service.MonitoringService = None

    workspace_settings_service: workspace_settings_service.WorkspaceSettingsService = None

    skill_service: skill_service.SkillService = None

    skill_mgr: skill_mgr.SkillManager = None

    maintenance_service: maintenance_service.MaintenanceService = None

    # Agent runner subsystem
    runner_registry: RunnerRegistry = None

    runner_default_config_service: RunnerDefaultConfigService = None

    agent_run_orchestrator: AgentRunOrchestrator = None

    blocking_executor: bounded_executor.BoundedThreadPoolExecutor | None = None
    event_loop_monitor: event_loop_monitor.EventLoopLagMonitor
    gc_maintainer: gc_maintenance.GarbageCollectionMaintainer | None = None

    def __init__(self):
        self._shutdown_lock = asyncio.Lock()
        self._shutdown_complete = False
        self.shutdown_started = asyncio.Event()
        self._shutdown_task: asyncio.Task | None = None
        self.event_loop_monitor = event_loop_monitor.EventLoopLagMonitor()

    def heartbeat_source(self) -> HeartbeatSource:
        """Wire the heartbeat after boot, once the plugin and skill managers exist."""
        from ..telemetry import usage
        from .heartbeat import RuntimeHeartbeatSource

        def set_default_workspace(workspace_uuid: str) -> None:
            self._telemetry_default_workspace = workspace_uuid

        return RuntimeHeartbeatSource(
            config=self.instance_config,
            persistence=self.persistence_mgr,
            workspaces=self.workspace_service,
            platform=self.platform_mgr,
            pipelines=self.pipeline_mgr,
            plugins=self.plugin_connector,
            tools=self.tool_mgr,
            rag=self.rag_mgr,
            skills=self.skill_mgr,
            box=self.box_service,
            alerts=self.alert_service,
            enabled=lambda: usage.enabled(self),
            set_default_workspace=set_default_workspace,
        )

    def get_runtime_resource_stats(self) -> dict[str, object]:
        """Return aggregate O(1) counters for liveness and soak validation."""

        try:
            asyncio_tasks = len(asyncio.all_tasks(self.event_loop))
        except (RuntimeError, TypeError):
            asyncio_tasks = 0

        task_stats = self.task_mgr.get_stats() if self.task_mgr is not None else {}
        query_pool_stats = {}
        if self.query_pool is not None:
            query_pool_stats = {
                'queued': len(self.query_pool.queries),
                'cached': len(self.query_pool.cached_queries),
                'active_workspaces': len(self.query_pool.active_query_count_by_workspace),
            }

        model_stats = {}
        if self.model_mgr is not None:
            model_stats = {
                'loaded_workspaces': self.model_mgr.loaded_workspaces,
                'evictions_total': self.model_mgr.evictions_total,
                'lazy_loads_total': self.model_mgr.lazy_loads_total,
                'providers': len(self.model_mgr.provider_dict),
                'llms': len(self.model_mgr.llm_model_dict),
                'embeddings': len(self.model_mgr.embedding_model_dict),
                'rerankers': len(self.model_mgr.rerank_model_dict),
            }

        runtime_stats = {
            'bots': len(getattr(self.platform_mgr, '_bots_by_key', {})),
            'pipelines': len(getattr(self.pipeline_mgr, '_pipelines_by_key', {})),
            'knowledge_bases': len(getattr(self.rag_mgr, 'knowledge_bases', {})),
            'message_aggregation_buffers': len(getattr(self.msg_aggregator, 'buffers', {})),
            'message_aggregation_scopes': len(
                getattr(
                    self.msg_aggregator,
                    '_buffer_counts_by_scope',
                    {},
                )
            ),
            'plugin_installations': len(
                getattr(
                    self.plugin_connector,
                    '_known_desired_states',
                    {},
                )
            ),
            'plugin_runtime_connected': bool(
                self.plugin_connector is not None
                and getattr(self.plugin_connector, '_runtime_available', lambda: False)()
            ),
        }
        mcp_loader = getattr(self.tool_mgr, 'mcp_tool_loader', None)
        runtime_stats.update(
            {
                'mcp_sessions': len(getattr(mcp_loader, '_sessions', {})),
                'mcp_host_tasks': len(getattr(mcp_loader, '_hosted_mcp_tasks', ())),
                'mcp_dispatch_tasks': len(getattr(mcp_loader, '_host_dispatch_tasks', ())),
                'mcp_projection_retirements': len(getattr(mcp_loader, '_pending_projection_retirements', ())),
                'mcp_projection_reconcile_active': int(
                    (
                        projection_task := getattr(
                            mcp_loader,
                            '_projection_reconcile_task',
                            None,
                        )
                    )
                    is not None
                    and not projection_task.done()
                ),
            }
        )

        directory_stats = {}
        directory_snapshot = getattr(self.directory_projection_service, 'resource_snapshot', None)
        if callable(directory_snapshot):
            directory_stats = directory_snapshot()

        database_stats = {}
        database_snapshot = getattr(self.persistence_mgr, 'get_resource_stats', None)
        if callable(database_snapshot):
            database_stats = database_snapshot()

        runtime_ops_stats = {}
        runtime_ops_reporter = getattr(self.plugin_connector, 'runtime_ops_reporter', None)
        if runtime_ops_reporter is not None:
            runtime_ops_stats = runtime_ops_reporter.get_stats()

        telemetry_stats = {}
        telemetry_health = getattr(self.telemetry, 'health', None)
        if callable(telemetry_health):
            try:
                telemetry_stats = telemetry_health()
            except Exception:
                telemetry_stats = {}

        return {
            'asyncio_tasks': asyncio_tasks,
            'event_loop': self.event_loop_monitor.snapshot(),
            'gc': (self.gc_maintainer.snapshot() if self.gc_maintainer is not None else {}),
            'blocking_executor': (self.blocking_executor.snapshot() if self.blocking_executor is not None else {}),
            'application_tasks': task_stats,
            'database_pool': database_stats,
            'directory': directory_stats,
            'query_pool': query_pool_stats,
            'models': model_stats,
            'runtimes': runtime_stats,
            'runtime_ops': runtime_ops_stats,
            'telemetry': telemetry_stats,
        }

    async def initialize(self):
        pass

    async def _initialize_plugin_runtime(self) -> None:
        try:
            await self.plugin_connector.initialize()
            if self.startup_timer is not None:
                self.startup_timer.finish('plugin_runtime_ready')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.warning(f'Plugin runtime unavailable during startup; reconnecting in background: {exc}')
            self.plugin_connector.schedule_reconnect()
        finally:
            if self.scheduler_mgr is not None:
                await self.scheduler_mgr.set_ready()

    def _start_plugin_runtime_initialization(self) -> asyncio.Task | None:
        task = getattr(self, '_plugin_runtime_initialization_task', None)
        if task is not None and not task.done():
            return task
        # This is application lifecycle work, not a request side effect. It must
        # not wait on PersistenceManager's after-commit gate at boot.
        task = asyncio.create_task(
            self._initialize_plugin_runtime(),
            name='plugin-runtime-initialization',
        )
        self._plugin_runtime_initialization_task = task
        return task

    async def _serve_agent_events(self):
        await asyncio.shield(self._plugin_runtime_initialization_task)
        await self.agent_run_orchestrator.handoffs.serve()

    async def _project_workflow_schedules(self, workflow_service) -> None:
        try:
            count = await workflow_service.reconcile_all_schedules()
            if count:
                self.logger.info(f'Projected schedule triggers of {count} workflow(s) into scheduled tasks.')
        except Exception as exc:
            self.logger.warning(f'Projecting workflow schedules failed: {type(exc).__name__}: {exc}')

    async def run(self):
        for binding in await self.workspace_service.list_active_execution_bindings():
            await self.monitoring_service.initialize_session_summaries(binding.workspace_uuid)
        if self.startup_timer is not None:
            self.startup_timer.lap('session_summaries')
        self.event_loop_monitor.start()
        self._start_gc_maintenance()
        from ..utils.execution_lease import maintain_execution_leases

        self.task_mgr.create_task(
            maintain_execution_leases(self),
            name='execution-lease-maintenance',
            scopes=[core_entities.LifecycleControlScope.APPLICATION],
        )
        try:
            if (
                self.directory_projection_service is not None
                and getattr(self, 'directory_projection_task', None) is None
            ):
                self.directory_projection_task = self.task_mgr.create_task(
                    self.directory_projection_service.run(),
                    name='cloud-directory-projection',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )
            if self.cloud_model_catalog_service is not None:
                self.task_mgr.create_task(
                    self.cloud_model_catalog_service.run(),
                    name='cloud-model-catalog-sync',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )
            if self.cloud_sandbox_config_service is not None:
                self.task_mgr.create_task(
                    self.cloud_sandbox_config_service.run(),
                    name='cloud-sandbox-config-sync',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )
            if self.manifest_refresh_service is not None:
                self.task_mgr.create_task(
                    self.manifest_refresh_service.run(),
                    name='cloud-manifest-refresh',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )

            # 后续可能会允许动态重启其他任务
            # 故为了防止程序在非 Ctrl-C 情况下退出，这里创建一个不会结束的协程
            async def never_ending():
                while True:
                    await asyncio.sleep(1)

            self.task_mgr.create_task(
                self.platform_mgr.run(),
                name='platform-manager',
                scopes=[
                    core_entities.LifecycleControlScope.APPLICATION,
                    core_entities.LifecycleControlScope.PLATFORM,
                ],
            )
            if getattr(self, 'workflow_scheduler', None) is not None and self.scheduler_mgr is None:
                self.task_mgr.create_task(
                    self.workflow_scheduler.run(),
                    name='workflow-scheduler',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )
            if self.alert_service is not None:
                self.task_mgr.create_task(
                    self.alert_service.run(),
                    name='workspace-alerts',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )
            self.task_mgr.create_task(
                self.ctrl.run(),
                name='query-controller',
                scopes=[core_entities.LifecycleControlScope.APPLICATION],
            )
            self.task_mgr.create_task(
                self.http_ctrl.run(),
                name='http-api-controller',
                scopes=[core_entities.LifecycleControlScope.APPLICATION],
            )
            self._start_plugin_runtime_initialization()

            if self.agent_run_orchestrator is not None:
                self.task_mgr.create_task(
                    self._serve_agent_events(),
                    name='agent-event-handoffs',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )

            # Start the scheduler in the background. Its run loop waits for
            # the plugin/runtime readiness signal, or its bounded timeout.
            if self.scheduler_mgr is not None:
                await self.scheduler_mgr.start(wait_for_ready=False)
                workflow_service = getattr(self, 'workflow_service', None)
                if workflow_service is not None and callable(
                    getattr(workflow_service, 'reconcile_all_schedules', None)
                ):
                    self.task_mgr.create_task(
                        self._project_workflow_schedules(workflow_service),
                        name='workflow-schedule-projection',
                        scopes=[core_entities.LifecycleControlScope.APPLICATION],
                    )

            # Telemetry instance heartbeat (startup + daily); respects
            # space.disable_telemetry via TelemetryManager.send().
            if self.telemetry is not None:
                from ..telemetry import heartbeat as telemetry_heartbeat

                self.task_mgr.create_task(
                    telemetry_heartbeat.heartbeat_loop(
                        self.heartbeat_source(), send=self.telemetry.send, logger=self.logger
                    ),
                    name='telemetry-heartbeat',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )

            monitoring_cfg = self.instance_config.data.get('monitoring', {})
            auto_cleanup_cfg = monitoring_cfg.get('auto_cleanup', {})
            monitoring_enabled = (
                auto_cleanup_cfg.get('enabled', True)
                or getattr(getattr(self, 'deployment', None), 'mode', None) == 'cloud'
            )
            retention_days = self._get_positive_int_config(
                auto_cleanup_cfg.get('retention_days', 30),
                default=30,
                name='monitoring.auto_cleanup.retention_days',
            )
            delete_batch_size = self._get_positive_int_config(
                auto_cleanup_cfg.get('delete_batch_size', 1000),
                default=1000,
                name='monitoring.auto_cleanup.delete_batch_size',
            )
            monitoring_interval_seconds = (
                self._get_positive_float_config(
                    auto_cleanup_cfg.get('check_interval_hours', 1),
                    default=1,
                    name='monitoring.auto_cleanup.check_interval_hours',
                )
                * 3600
            )

            storage_cleanup_cfg = self.instance_config.data.get('storage', {}).get('cleanup', {})
            storage_enabled = storage_cleanup_cfg.get('enabled', True) and self.maintenance_service is not None
            storage_interval_seconds = (
                self._get_positive_float_config(
                    storage_cleanup_cfg.get('check_interval_hours', 1),
                    default=1,
                    name='storage.cleanup.check_interval_hours',
                )
                * 3600
            )

            # Operation-log retention piggybacks on the shared maintenance loop
            # instead of starting another long-lived task, so enabling
            # traceability adds no scheduling cost of its own.
            operation_log_cleanup_cfg = self.instance_config.data.get('operation_log', {}).get('auto_cleanup', {})
            operation_log_enabled = (
                operation_log_cleanup_cfg.get('enabled', True) and self.workspace_settings_service is not None
            )
            operation_log_interval_seconds = (
                self._get_positive_float_config(
                    operation_log_cleanup_cfg.get('check_interval_hours', 1),
                    default=1,
                    name='operation_log.auto_cleanup.check_interval_hours',
                )
                * 3600
            )

            maintenance_intervals: dict[str, float] = {}
            if self.persistence_mgr is not None:
                maintenance_intervals['scheduled_runs'] = monitoring_interval_seconds
            if monitoring_enabled:
                maintenance_intervals['monitoring'] = monitoring_interval_seconds
            if storage_enabled:
                maintenance_intervals['storage'] = storage_interval_seconds
            if self.workspace_collaboration_service is not None:
                maintenance_intervals['invitations'] = 3600.0
            if operation_log_enabled:
                maintenance_intervals['operation_logs'] = operation_log_interval_seconds
            if self.persistence_mgr is not None:
                # Each Workspace sets how long assistant conversations are kept; 0 keeps them.
                maintenance_intervals['assistant_records'] = 3600.0
            if getattr(self, 'workflow_service', None) is not None:
                # Workflow runs lost with a stopped process would otherwise stay "running".
                maintenance_intervals['workflow_runs'] = 3600.0
            if getattr(self, 'box_service', None) is not None and getattr(self.box_service, 'enabled', False):
                # Files of assistant sandboxes nobody used for box.assistant_sandbox_retention_days.
                maintenance_intervals['assistant_sandbox'] = 3600.0
            dedicated_members = None
            if getattr(self, 'user_service', None) is not None:
                dedicated_members = self.user_service._space_dedicated_members()
            if dedicated_members is not None:
                # Dedicated Cloud instances re-check Space-managed members so a
                # removal on LangBot Space takes effect without a new login.
                maintenance_intervals['dedicated_members'] = 600.0

            if maintenance_intervals:

                async def run_maintenance_pass(due: set[str]) -> bool:
                    try:
                        bindings = await self.workspace_service.list_active_execution_bindings()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.logger.warning(f'Resource maintenance Workspace discovery failed: {exc}')
                    else:
                        for binding in bindings:
                            context = ExecutionContext(
                                instance_uuid=binding.instance_uuid,
                                workspace_uuid=binding.workspace_uuid,
                                placement_generation=binding.placement_generation,
                                trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
                            )
                            if 'monitoring' in due:
                                try:
                                    deleted = await self.monitoring_service.cleanup_expired_records(
                                        context,
                                        retention_days,
                                        batch_size=delete_batch_size,
                                    )
                                    total_deleted = sum(deleted.values())
                                    if total_deleted > 0:
                                        self.logger.info(
                                            f'Monitoring auto-cleanup: deleted {total_deleted} expired records '
                                            f'for Workspace {context.workspace_uuid} '
                                            f'(retention={retention_days}d): {deleted}'
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Monitoring auto-cleanup failed for Workspace {context.workspace_uuid}: {exc}'
                                    )
                            if 'assistant_records' in due:
                                try:
                                    from ..api.http.service.assistant_records import shared_records

                                    removed = await shared_records(self).cleanup(context.workspace_uuid)
                                    if any(removed.values()):
                                        self.logger.info(
                                            f'Assistant record retention for Workspace {context.workspace_uuid}: '
                                            f'removed {removed}'
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Assistant record retention failed for '
                                        f'Workspace {context.workspace_uuid}: {exc}'
                                    )
                            if 'workflow_runs' in due:
                                try:
                                    stale = await self.workflow_service.fail_stale_runs(context)
                                    if stale:
                                        self.logger.warning(
                                            f'{stale} workflow runs of Workspace {context.workspace_uuid} '
                                            f'stopped with their process; marked as failed'
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Workflow run cleanup failed for Workspace {context.workspace_uuid}: {exc}'
                                    )
                            if 'assistant_sandbox' in due:
                                try:
                                    from ..box.agent_retention import cleanup_idle_agent_directories

                                    await cleanup_idle_agent_directories(self.box_service, context)
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Agent workspace cleanup failed for Workspace {context.workspace_uuid}: {type(exc).__name__}'
                                    )
                                try:
                                    if await self.box_service.assistant.cleanup_idle(context):
                                        self.logger.info(
                                            f'Assistant sandbox of Workspace {context.workspace_uuid} '
                                            f'was idle past its retention; its files were deleted'
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Assistant sandbox cleanup failed for '
                                        f'Workspace {context.workspace_uuid}: {exc}'
                                    )
                            if 'scheduled_runs' in due:
                                try:
                                    scheduler_repository = SchedulerRepository(self.persistence_mgr)
                                    await scheduler_repository.reconcile_workspace_counter(context.workspace_uuid)
                                    removed = await scheduler_repository.cleanup_terminal_runs(
                                        context.workspace_uuid,
                                        datetime.datetime.now(datetime.timezone.utc)
                                        - datetime.timedelta(days=retention_days),
                                        batch_size=delete_batch_size,
                                    )
                                    if removed:
                                        self.logger.info(
                                            f'Scheduled task run cleanup for Workspace {context.workspace_uuid}: '
                                            f'removed {removed} terminal records'
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Scheduled task run cleanup failed for '
                                        f'Workspace {context.workspace_uuid}: {exc}'
                                    )
                            if 'storage' in due:
                                try:
                                    deleted = await self.maintenance_service.cleanup_expired_files(context)
                                    total_deleted = sum(deleted.values())
                                    if total_deleted > 0:
                                        self.logger.info(
                                            f'Storage maintenance for Workspace {context.workspace_uuid}: '
                                            f'cleaned expired storage data: {deleted}'
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Storage maintenance failed for Workspace {context.workspace_uuid}: {exc}'
                                    )
                            if 'operation_logs' in due:
                                # Retention is per Workspace, so this must run
                                # inside the binding loop; left outside it only
                                # the last discovered Workspace would ever be
                                # pruned while the others grew unbounded.
                                try:
                                    report = await self.workspace_settings_service.prune(
                                        context.workspace_uuid,
                                    )
                                    removed = report['expired'] + report['trimmed']
                                    if removed > 0:
                                        self.logger.info(
                                            f'Operation log auto-cleanup for Workspace '
                                            f'{context.workspace_uuid}: removed {removed} records'
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(
                                        f'Operation log auto-cleanup failed for '
                                        f'Workspace {context.workspace_uuid}: {exc}'
                                    )
                        if 'dedicated_members' in due and dedicated_members is not None:
                            try:
                                removed_members = await dedicated_members.sync_all()
                                if removed_members:
                                    self.logger.info(
                                        f'Removed {removed_members} member(s) no longer invited on LangBot Space'
                                    )
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                self.logger.warning(f'Space dedicated member sync failed: {exc}')
                        if 'invitations' in due:
                            try:
                                await self.workspace_collaboration_service.cleanup_expired_invitations(
                                    active_bindings=bindings,
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                self.logger.warning(f'Expired Workspace invitation cleanup failed: {exc}')
                    return True

                async def resource_maintenance_loop():
                    """Share tenant discovery and serialize periodic maintenance."""

                    loop = asyncio.get_running_loop()
                    started_at = loop.time()
                    next_due = {name: started_at + interval for name, interval in maintenance_intervals.items()}
                    while True:
                        await asyncio.sleep(max(min(next_due.values()) - loop.time(), 0.0))
                        observed_at = loop.time()
                        due = {name for name, due_at in next_due.items() if due_at <= observed_at}
                        if not due:
                            continue
                        replica_coordinator = getattr(self, 'replica_coordinator', None)
                        if replica_coordinator is not None and replica_coordinator.enabled:
                            maintenance_ttl = max(replica_coordinator.config.lease_ttl_seconds, 120.0)
                            maintenance_lease = await replica_coordinator.try_acquire_lease(
                                replica_coordination.LEASE_KIND_MAINTENANCE,
                                'resource_maintenance',
                                ttl_seconds=maintenance_ttl,
                            )
                            if maintenance_lease is None:
                                retry_in = min(10.0, max(1.0, min(maintenance_intervals.values())))
                                retry_at = loop.time() + retry_in
                                for name in due:
                                    next_due[name] = retry_at
                                continue
                            async with replica_coordinator.maintain_lease(
                                maintenance_lease,
                                ttl_seconds=maintenance_ttl,
                            ):
                                await run_maintenance_pass(due)
                                try:
                                    await replica_coordinator.prune_expired()
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self.logger.warning(f'Replica coordination prune failed: {exc}')
                        else:
                            await run_maintenance_pass(due)

                        completed_at = loop.time()
                        for name in due:
                            next_due[name] = completed_at + maintenance_intervals[name]

                self.task_mgr.create_task(
                    resource_maintenance_loop(),
                    name='resource-maintenance',
                    scopes=[core_entities.LifecycleControlScope.APPLICATION],
                )

            self.task_mgr.create_task(
                never_ending(),
                name='never-ending-task',
                scopes=[core_entities.LifecycleControlScope.APPLICATION],
            )

            await self.print_web_access_info()
            if self.startup_timer is not None:
                self.startup_timer.milestone('application_tasks_started')
            await self.task_mgr.wait_all()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.logger.error(f'Application runtime fatal exception: {e}')
            self.logger.debug(f'Traceback: {traceback.format_exc()}')

    def _start_gc_maintenance(self) -> None:
        """Bound cyclic garbage from reconnecting adapters (see gc_maintenance)."""

        if self.gc_maintainer is None:
            system_cfg = (getattr(self, 'instance_config', None) and self.instance_config.data.get('system')) or {}
            gc_cfg = system_cfg.get('gc') or {}
            try:
                self.gc_maintainer = gc_maintenance.GarbageCollectionMaintainer(
                    freeze_after_seconds=gc_cfg.get(
                        'freeze_after_seconds', gc_maintenance.DEFAULT_FREEZE_AFTER_SECONDS
                    ),
                    collect_interval_seconds=gc_cfg.get(
                        'collect_interval_seconds', gc_maintenance.DEFAULT_COLLECT_INTERVAL_SECONDS
                    ),
                    gen0_threshold=gc_cfg.get('gen0_threshold', gc_maintenance.DEFAULT_GEN0_THRESHOLD),
                    logger=self.logger,
                )
            except (TypeError, ValueError) as exc:
                self.logger.warning(f'Invalid system.gc config {gc_cfg!r}: {exc}; using defaults')
                self.gc_maintainer = gc_maintenance.GarbageCollectionMaintainer(logger=self.logger)
        self.gc_maintainer.start()

    def _get_positive_int_config(self, value, default: int, name: str) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            self.logger.warning(f'Invalid {name}: {value!r}, using {default}')
            return default
        if parsed < 1:
            self.logger.warning(f'Invalid {name}: {value!r}, using {default}')
            return default
        return parsed

    def _get_positive_float_config(self, value, default: float, name: str) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            self.logger.warning(f'Invalid {name}: {value!r}, using {default}')
            return default
        if parsed <= 0:
            self.logger.warning(f'Invalid {name}: {value!r}, using {default}')
            return default
        return parsed

    async def shutdown(self):
        """Stop application work and deterministically release runtime resources."""
        async with self._shutdown_lock:
            if self._shutdown_complete:
                return
            self.shutdown_started.set()

            if self.task_mgr is not None:
                self.task_mgr.cancel_by_scope(core_entities.LifecycleControlScope.APPLICATION)
            # The scheduler owns its own loop. Stop dispatch before waiting on HTTP.
            if self.scheduler_mgr is not None:
                with contextlib.suppress(Exception):
                    await self.scheduler_mgr.shutdown(drain_timeout=10.0)
            # Hypercorn closes the listener on cancellation but existing HTTP
            # requests can still need the Runtime. Drain before disposing it.
            server = getattr(self.http_ctrl, 'server_task', None)
            if isinstance(server, asyncio.Task) and server is not asyncio.current_task():
                await asyncio.wait({server}, timeout=_HTTP_DRAIN_SECONDS)
            plugin_runtime_task = getattr(self, '_plugin_runtime_initialization_task', None)
            if plugin_runtime_task is not None and not plugin_runtime_task.done():
                plugin_runtime_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await plugin_runtime_task
            with contextlib.suppress(Exception):
                await self.event_loop_monitor.stop()
            if self.gc_maintainer is not None:
                with contextlib.suppress(Exception):
                    await self.gc_maintainer.stop()
            mcp_mount = getattr(self.http_ctrl, 'mcp_mount', None)
            if mcp_mount is not None:
                with contextlib.suppress(Exception):
                    await mcp_mount.stop_session_manager()
            if self.platform_mgr is not None:
                with contextlib.suppress(Exception):
                    await self.platform_mgr.shutdown()
            if self.tool_mgr is not None:
                with contextlib.suppress(Exception):
                    await self.tool_mgr.shutdown()
            if self.model_mgr is not None:
                with contextlib.suppress(Exception):
                    await self.model_mgr.shutdown()
            if self.box_service is not None:
                with contextlib.suppress(Exception):
                    await self.box_service.shutdown()
            if self.plugin_connector is not None:
                with contextlib.suppress(Exception):
                    await self.plugin_connector.aclose()
            if self.telemetry is not None:
                with contextlib.suppress(Exception):
                    await self.telemetry.shutdown()
            if self.vector_db_mgr is not None:
                with contextlib.suppress(Exception):
                    await self.vector_db_mgr.shutdown()
            if self.storage_mgr is not None:
                with contextlib.suppress(Exception):
                    await self.storage_mgr.shutdown()
            manifest_provider = getattr(self.deployment, 'manifest_provider', None)
            if manifest_provider is not None:
                with contextlib.suppress(Exception):
                    await manifest_provider.aclose()

            if self.task_mgr is not None:
                tasks = [wrapper.task for wrapper in self.task_mgr.tasks if not wrapper.task.done()]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await httpclient.close_all()
            if self.replica_coordinator is not None:
                with contextlib.suppress(Exception):
                    await self.replica_coordinator.cancel_active_renewals()
                with contextlib.suppress(Exception):
                    await self.replica_coordinator.release_all_leases()
            persistence_shutdown = getattr(self.persistence_mgr, 'shutdown', None)
            if callable(persistence_shutdown):
                with contextlib.suppress(Exception):
                    await persistence_shutdown()
            else:
                # Compatibility for lightweight test/application doubles.
                persistence_db = getattr(self.persistence_mgr, 'db', None)
                persistence_engine = getattr(persistence_db, 'engine', None)
                if persistence_engine is not None:
                    with contextlib.suppress(Exception):
                        await persistence_engine.dispose()
            self._shutdown_complete = True

    @property
    def stopping(self) -> bool:
        """Whether shutdown has begun; late work must not reopen resources."""
        return self.shutdown_started.is_set()

    def dispose(self):
        """Compatibility wrapper for callers that cannot await shutdown."""
        if self._shutdown_complete:
            return
        loop = self.event_loop
        if loop is not None and not loop.is_closed():
            if self._shutdown_task is None or self._shutdown_task.done():
                self._shutdown_task = loop.create_task(self.shutdown())
            return
        if self.plugin_connector is not None:
            self.plugin_connector.dispose()
        if self.box_service is not None:
            self.box_service.dispose()

    async def print_web_access_info(self):
        """Print access webui tips"""

        from ..utils import paths

        frontend_path = paths.get_frontend_path()

        if not os.path.exists(frontend_path):
            self.logger.warning('WebUI 文件缺失，请根据文档部署：https://langbot.app/docs/zh')
            self.logger.warning(
                'WebUI files are missing, please deploy according to the documentation: https://langbot.app/docs/en'
            )
            return

        host_ip = '127.0.0.1'

        port = self.instance_config.data['api']['port']

        tips = f"""
=======================================
✨ Access WebUI / 访问管理面板

🏠 Local Address: http://{host_ip}:{port}/
🌐 Public Address: http://<Your Public IP>:{port}/

📌 Running this program in a container? Please ensure that the {port} port is exposed
=======================================
""".strip()
        for line in tips.split('\n'):
            self.logger.info(line)
