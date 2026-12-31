from __future__ import annotations

from .. import stage, app, entities as core_entities
from ...utils import version, proxy, constants
from ...pipeline import pool, controller, pipelinemgr
from ...pipeline import aggregator as message_aggregator
from ...box import service as box_service
from ...plugin import connector as plugin_connector
from ...command import cmdmgr
from ...provider.session import sessionmgr as llm_session_mgr
from ...provider.modelmgr import modelmgr as llm_model_mgr
from ...provider.tools import toolmgr as llm_tool_mgr
from ...rag.knowledge import kbmgr as rag_mgr
from ...rag.service import RAGRuntimeService
from ...platform import botmgr as im_mgr
from ...platform.webhook_pusher import WebhookPusher
from ...persistence import mgr as persistencemgr
from ...persistence.repositories.schedule import SchedulerRepository
from ...schedule.engine import SchedulerEngine
from ...api.http.controller import main as http_controller
from ...api.http.service import user as user_service
from ...api.http.service import space as space_service
from ...api.http.service import totp as totp_service
from ...api.http.service import model as model_service
from ...api.http.service import provider as provider_service
from ...api.http.service import pipeline as pipeline_service
from ...api.http.service import workflow as workflow_service
from ...api.http.service import agent as agent_service
from ...api.http.service import schedule as schedule_service
from ...api.http.service import bot as bot_service
from ...api.http.service import knowledge as knowledge_service
from ...api.http.service import mcp as mcp_service
from ...api.http.service import apikey as apikey_service
from ...api.http.service import webhook as webhook_service
from ...skill import repository as skill_repository
from ...api.http.service import monitoring as monitoring_service
from ...operation_trace import service as operation_trace_service
from ...api.http.service import skill as skill_service
from ...skill import manager as skill_mgr
from ...api.http.service import maintenance as maintenance_service
from ...discover import engine as discover_engine
from ...storage import mgr as storagemgr
from ...utils import logcache
from ...vector import mgr as vectordb_mgr
from .. import taskmgr
from ...telemetry import telemetry as telemetry_module
from ...survey import manager as survey_module
from ...agent.runner import RunnerRegistry, AgentRunOrchestrator, RunnerDefaultConfigService
from ...workspace import service as workspace_service_module
from ...workspace import collaboration as workspace_collaboration_module
from ...workspace import invitation_delivery as invitation_delivery_module
from ...notification import email as email_notification_module
from ...alerts import service as alert_service_module
from ...cloud import bootstrap as cloud_bootstrap
from ...cloud import launch as cloud_launch_module
from ...cloud import support_admin as cloud_support_admin_module
from ...cloud.directory import directory_projection_limits_from_config
from ...cloud.directory_projection import DirectoryProjectionService
from ...cloud.entitlements import EntitlementResolver
from ...cloud.model_catalog import APPLIED_CATALOG_MARKER_KEY, CloudModelCatalogSyncService
from ...api.http.context import ExecutionContext, PrincipalContext, PrincipalType
from ...api.application import ApplicationAPI
from ...api.http.authz import WorkspaceRequiredError


@stage.stage_class('BuildAppStage')
class BuildAppStage(stage.BootingStage):
    """Build LangBot application"""

    async def run(self, ap: app.Application):
        """Build LangBot application"""
        timer = getattr(ap, 'startup_timer', None)

        def lap(name: str) -> None:
            if timer is not None:
                timer.lap(name)

        # Multi-Workspace mode is selected only by an installed closed
        # bootstrap that returns a verified Manifest receipt. Mutable values
        # such as system.edition are intentionally absent from this boundary.
        deployment = await cloud_bootstrap.resolve_deployment(
            instance_uuid=constants.instance_id,
            instance_config=ap.instance_config.data,
        )
        lap('resolve_deployment')
        ap.deployment = deployment
        ap.deployment_admission = cloud_bootstrap.DeploymentAdmissionGuard(
            constants.instance_id,
            deployment,
        )
        ap.manifest_refresh_service = (
            cloud_bootstrap.CloudManifestRefreshService(
                ap.deployment_admission,
                deployment.manifest_provider,
                ap.logger,
            )
            if deployment.multi_workspace_enabled
            else None
        )
        ap.entitlement_resolver = (
            EntitlementResolver(
                constants.instance_id,
                deployment.entitlement_provider,
                deployment_admission=ap.deployment_admission.require_active,
            )
            if deployment.multi_workspace_enabled
            else None
        )

        ap.task_mgr = taskmgr.AsyncTaskManager(ap)

        discover = discover_engine.ComponentDiscoveryEngine(ap)
        discover.discover_blueprint('templates/components.yaml')
        ap.discover = discover
        lap('discover_blueprint')

        space_service_inst = space_service.SpaceService(ap)
        ap.space_service = space_service_inst

        llm_model_service_inst = model_service.LLMModelsService(ap)
        ap.llm_model_service = llm_model_service_inst

        embedding_models_service_inst = model_service.EmbeddingModelsService(ap)
        ap.embedding_models_service = embedding_models_service_inst

        rerank_models_service_inst = model_service.RerankModelsService(ap)
        ap.rerank_models_service = rerank_models_service_inst

        asr_models_service_inst = model_service.ASRModelsService(ap)
        ap.asr_models_service = asr_models_service_inst

        tts_models_service_inst = model_service.TTSModelsService(ap)
        ap.tts_models_service = tts_models_service_inst

        provider_service_inst = provider_service.ModelProviderService(ap)
        ap.provider_service = provider_service_inst

        pipeline_service_inst = pipeline_service.PipelineService(ap)
        ap.pipeline_service = pipeline_service_inst
        ap.workflow_service = workflow_service.WorkflowService(ap)
        from ...workflow.scheduler import WorkflowScheduler

        ap.workflow_scheduler = WorkflowScheduler(ap)

        agent_service_inst = agent_service.AgentService(ap)
        ap.agent_service = agent_service_inst

        bot_service_inst = bot_service.BotService(ap)
        ap.bot_service = bot_service_inst

        knowledge_service_inst = knowledge_service.KnowledgeService(ap)
        ap.knowledge_service = knowledge_service_inst

        mcp_service_inst = mcp_service.MCPService(ap)
        ap.mcp_service = mcp_service_inst

        workspace_settings_service_inst = operation_trace_service.WorkspaceSettingsService(ap)
        ap.workspace_settings_service = workspace_settings_service_inst

        apikey_service_inst = apikey_service.ApiKeyService(ap)
        ap.apikey_service = apikey_service_inst

        webhook_service_inst = webhook_service.WebhookService(ap)
        ap.webhook_service = webhook_service_inst

        ap.skill_repository = skill_repository.SkillRepository(ap)
        skill_service_inst = skill_service.SkillService(ap)
        ap.skill_service = skill_service_inst
        ap.application_api = ApplicationAPI(ap)
        lap('construct_services')

        proxy_mgr = proxy.ProxyManager(ap)
        await proxy_mgr.initialize()
        ap.proxy_mgr = proxy_mgr

        ver_mgr = version.VersionManager(ap)
        await ver_mgr.initialize()
        ap.ver_mgr = ver_mgr
        lap('proxy_and_version')

        log_cache = logcache.LogCache()
        ap.log_cache = log_cache

        storage_mgr_inst = storagemgr.StorageMgr(ap)
        ap.storage_mgr = storage_mgr_inst
        await storage_mgr_inst.initialize()
        lap('storage')

        from ...storage.artifacts import ArtifactService
        from ...storage.artifact_publication import ArtifactPublicationService

        ap.artifact_service = ArtifactService(ap)
        ap.artifact_publication_service = ArtifactPublicationService(ap)

        persistence_mgr_inst = persistencemgr.PersistenceManager(
            ap,
            mode=persistencemgr.PersistenceMode(deployment.persistence_mode),
        )
        ap.persistence_mgr = persistence_mgr_inst
        await persistence_mgr_inst.initialize()
        lap('persistence')
        schedule_repository = SchedulerRepository(ap.persistence_mgr)
        ap.schedule_service = schedule_service.ScheduleService(ap, repository=schedule_repository)

        from ...persistence import bot_command_migration

        if deployment.multi_workspace_enabled:
            ap.cloud_owner_languages = deployment.owner_language_provider
            directory_projection_service = DirectoryProjectionService(
                ap,
                deployment.directory_provider,
                constants.instance_id,
                limits=directory_projection_limits_from_config(ap.instance_config.data),
            )
            await directory_projection_service.initialize()
            lap('directory_projection')
            ap.directory_projection_service = directory_projection_service
            # Startup continues for a while after the first snapshot: platform
            # ports reconnect, knowledge bases and pipelines reload, and a cold
            # shared Runtime restore may still be running. Workspace admission
            # fails closed once the projection is older than its staleness
            # window, so keep refreshing it from the moment the first snapshot
            # is committed instead of after the rest of this stage.
            ap.directory_projection_task = ap.task_mgr.create_task(
                directory_projection_service.run(),
                name='cloud-directory-projection',
                scopes=[core_entities.LifecycleControlScope.APPLICATION],
            )

        workspace_policy = deployment.workspace_policy
        workspace_service_inst = workspace_service_module.WorkspaceService(
            ap,
            policy=workspace_policy,
        )
        if not workspace_policy.multi_workspace_enabled:
            await workspace_service_inst.ensure_singleton_workspace()
        ap.workspace_service = workspace_service_inst
        await bot_command_migration.migrate_global_command_config(ap)
        lap('workspace_service')
        from ...persistence.legacy_migration import WorkspaceMigration
        from ...skill.migration import MIGRATION_DOMAIN as skill_domain, initialize_skill_migration
        from ...storage.migration import MIGRATION_DOMAIN as storage_domain, initialize_storage_migration

        startup_metadata = None
        if workspace_policy.multi_workspace_enabled:
            startup_metadata = (
                await workspace_service_inst.prime_startup_execution_bindings(
                    metadata_keys=(
                        APPLIED_CATALOG_MARKER_KEY,
                        operation_trace_service.OPERATION_LEVEL_KEY,
                        WorkspaceMigration.checkpoint_key(constants.instance_id, skill_domain),
                        WorkspaceMigration.checkpoint_key(constants.instance_id, storage_domain),
                    ),
                )
            ).metadata
            lap('startup_execution_bindings')

            if not isinstance(deployment, cloud_bootstrap.VerifiedCloudDeployment):
                raise RuntimeError('Multi-Workspace runtime requires a verified Cloud deployment')
            cloud_model_catalog_service = CloudModelCatalogSyncService(
                ap,
                deployment.model_catalog_provider,
                constants.instance_id,
            )
            await cloud_model_catalog_service.initialize(startup_metadata=startup_metadata)
            lap('cloud_model_catalog')
            ap.cloud_model_catalog_service = cloud_model_catalog_service
            if deployment.sandbox_config_provider is not None:
                from ...cloud.sandbox_config import CloudSandboxConfigSyncService

                cloud_sandbox_config_service = CloudSandboxConfigSyncService(
                    ap,
                    deployment.sandbox_config_provider,
                    constants.instance_id,
                )
                await cloud_sandbox_config_service.initialize()
                lap('cloud_sandbox_config')
                ap.cloud_sandbox_config_service = cloud_sandbox_config_service
            ap.cloud_usage_reporter = deployment.usage_reporter

        # Persistence and the Workspace directory are both ready now. Open the
        # cheap global traceability gate if any Workspace already has tracing
        # enabled, so a restart resumes recording without ever checking the
        # database on the request path.
        if ap.workspace_settings_service is not None:
            await ap.workspace_settings_service.prime_global_flag(startup_metadata=startup_metadata)

        ap.workspace_collaboration_service = workspace_collaboration_module.WorkspaceCollaborationService(
            ap,
            workspace_service_inst,
        )
        ap.email_service = email_notification_module.EmailService(ap)
        ap.invitation_delivery_service = invitation_delivery_module.InvitationDeliveryService(ap)
        ap.alert_service = alert_service_module.AlertService(ap)
        ap.support_admin_session_service = cloud_support_admin_module.SupportAdminSessionService(ap)
        ap.space_launch_service = cloud_launch_module.SpaceLaunchService(ap)

        user_service_inst = user_service.UserService(ap)
        ap.user_service = user_service_inst

        ap.totp_service = totp_service.TotpService(ap)

        async def resolve_singleton_execution_context() -> ExecutionContext:
            if workspace_policy.multi_workspace_enabled:
                raise WorkspaceRequiredError('Cloud runtime work requires an explicit Workspace context')
            binding = await workspace_service_inst.get_local_execution_binding()
            return ExecutionContext(
                instance_uuid=binding.instance_uuid,
                workspace_uuid=binding.workspace_uuid,
                placement_generation=binding.placement_generation,
                trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
            )

        concurrency_config = ap.instance_config.data.get('concurrency', {})
        ap.query_pool = pool.QueryPool(
            singleton_context_resolver=resolve_singleton_execution_context,
            max_queries=int(concurrency_config.get('pending_queries', 1000)),
            max_queries_per_workspace=int(concurrency_config.get('pending_queries_per_workspace', 100)),
        )

        # Telemetry manager: attach to app so other components can call via self.ap.telemetry
        telemetry_inst = telemetry_module.TelemetryManager(ap)
        ap.telemetry = telemetry_inst
        await telemetry_inst.initialize()

        # Survey manager
        survey_inst = survey_module.SurveyManager(ap)
        await survey_inst.initialize()
        ap.survey = survey_inst

        cmd_mgr_inst = cmdmgr.CommandManager(ap)
        await cmd_mgr_inst.initialize()
        ap.cmd_mgr = cmd_mgr_inst
        lap('telemetry_survey_commands')

        llm_model_mgr_inst = llm_model_mgr.ModelManager(ap)
        ap.model_mgr = llm_model_mgr_inst
        await llm_model_mgr_inst.initialize()
        lap('model_manager')

        llm_session_mgr_inst = llm_session_mgr.SessionManager(ap)
        await llm_session_mgr_inst.initialize()
        ap.sess_mgr = llm_session_mgr_inst

        box_service_inst = box_service.BoxService(ap)
        ap.box_service = box_service_inst
        await box_service_inst.initialize()
        lap('session_and_box')

        # No HTTP, plugin or bot writer may observe a partially imported catalog.

        config = ap.instance_config.data
        await initialize_skill_migration(
            ap,
            startup_metadata=startup_metadata,
            source_required=config.get('skills', {}).get('migration', {}).get('require_source', False),
        )
        await initialize_storage_migration(
            ap,
            startup_metadata=startup_metadata,
            source_required=config.get('storage', {}).get('migration', {}).get('require_source', False),
        )
        lap('skill_and_storage_migrations')

        llm_tool_mgr_inst = llm_tool_mgr.ToolManager(ap)
        ap.tool_mgr = llm_tool_mgr_inst
        await llm_tool_mgr_inst.initialize()
        lap('tool_manager')

        # Bot message policies are compiled lazily; routing and Messaging stages share this.
        from ...message_policy import manager as message_policy_manager

        ap.message_policy_mgr = message_policy_manager.MessagePolicyManager(ap)

        im_mgr_inst = im_mgr.PlatformManager(ap=ap)
        ap.platform_mgr = im_mgr_inst
        await im_mgr_inst.initialize()
        lap('platform_manager')

        # Initialize webhook pusher
        webhook_pusher_inst = WebhookPusher(ap)
        ap.webhook_pusher = webhook_pusher_inst

        pipeline_mgr = pipelinemgr.PipelineManager(ap)
        await pipeline_mgr.initialize()
        ap.pipeline_mgr = pipeline_mgr
        lap('pipeline_manager')

        # Initialize message aggregator (after pipeline_mgr, as it needs pipeline config)
        msg_aggregator_inst = message_aggregator.MessageAggregator(ap)
        ap.msg_aggregator = msg_aggregator_inst

        # Initialize skill manager
        skill_mgr_inst = skill_mgr.SkillManager(ap)
        await skill_mgr_inst.initialize()
        ap.skill_mgr = skill_mgr_inst
        lap('skill_manager')

        rag_mgr_inst = rag_mgr.RAGManager(ap)
        await rag_mgr_inst.initialize()
        ap.rag_mgr = rag_mgr_inst
        lap('rag_manager')

        # Initialize RAG Runtime Service for plugins
        ap.rag_runtime_service = RAGRuntimeService(ap)

        # 初始化向量数据库管理器
        vectordb_mgr_inst = vectordb_mgr.VectorDBManager(ap)
        ap.vector_db_mgr = vectordb_mgr_inst

        http_ctrl = http_controller.HTTPController(ap)
        ap.http_ctrl = http_ctrl
        await http_ctrl.initialize()
        lap('http_controller')

        monitoring_service_inst = monitoring_service.MonitoringService(ap)
        ap.monitoring_service = monitoring_service_inst

        maintenance_service_inst = maintenance_service.MaintenanceService(ap)
        ap.maintenance_service = maintenance_service_inst

        async def runtime_disconnect_callback(connector: plugin_connector.PluginRuntimeConnector) -> None:
            connector.schedule_reconnect()

        if ap.directory_projection_service is not None and getattr(ap, 'directory_projection_task', None) is None:
            # Fallback for a deployment that reached this point without the
            # startup task (see the projection start right after the first
            # snapshot is committed).
            ap.directory_projection_task = ap.task_mgr.create_task(
                ap.directory_projection_service.run(),
                name='cloud-directory-projection',
                scopes=[core_entities.LifecycleControlScope.APPLICATION],
            )

        plugin_connector_inst = plugin_connector.PluginRuntimeConnector(ap, runtime_disconnect_callback)
        ap.plugin_connector = plugin_connector_inst
        # Keep the scheduler kernel behind the persistence repository and
        # action registry seams.  Business executors can register themselves
        # later without introducing imports into ``pkg.schedule``.
        ap.scheduler_mgr = SchedulerEngine(
            schedule_repository,
            alert_notifier=None,
            logger=ap.logger,
        )
        workspace_service_inst.release_startup_execution_bindings()

        # Initialize agent runner subsystem
        runner_registry_inst = RunnerRegistry(ap)
        ap.runner_registry = runner_registry_inst

        runner_default_config_service_inst = RunnerDefaultConfigService(ap)
        ap.runner_default_config_service = runner_default_config_service_inst

        agent_run_orchestrator_inst = AgentRunOrchestrator(ap, runner_registry_inst)
        ap.agent_run_orchestrator = agent_run_orchestrator_inst
        from ...agent.schedule_executor import AgentScheduledExecutor
        from ...box.schedule_executor import BoxScriptScheduledExecutor
        from ...platform.schedule_conversation import ConversationScheduledExecutor
        from ...platform.schedule_delivery import ScheduleDeliveryService
        from ...platform.schedule_executor import BotMessageScheduledExecutor
        from ...plugin.schedule_executor import PluginScheduledExecutor
        from ...workflow.schedule_executor import WorkflowScheduledExecutor

        conversation_executor = ConversationScheduledExecutor(ap)
        member_sandbox = ap.schedule_service.resolve_member_sandbox
        ap.scheduler_mgr.registry.replace('conversation', conversation_executor)
        ap.scheduler_mgr.registry.replace(
            'agent',
            AgentScheduledExecutor(
                ap,
                conversation_executor=conversation_executor,
                member_sandbox=member_sandbox,
                bind_agent_run=schedule_repository.bind_agent_run,
            ),
        )
        ap.scheduler_mgr.registry.replace(
            'box_script', BoxScriptScheduledExecutor(ap, delivery_service=ScheduleDeliveryService(ap))
        )
        ap.scheduler_mgr.registry.replace('bot_message', BotMessageScheduledExecutor(ap))
        ap.scheduler_mgr.registry.replace('plugin_handler', PluginScheduledExecutor(ap))
        ap.scheduler_mgr.registry.replace('workflow', WorkflowScheduledExecutor(ap, member_sandbox=member_sandbox))

        def schedule_alert(workspace_uuid: str, event: str, details: dict) -> None:
            if event == 'circuit_open' and getattr(ap, 'alert_service', None) is not None:
                ap.alert_service.observe_failure(
                    workspace_uuid,
                    'scheduled_task_circuit_open',
                    str(details.get('run_uuid') or ''),
                    subject_name='Scheduled task',
                    error_type='circuit_open',
                    error_message=str(details.get('status_reason') or ''),
                )

        ap.scheduler_mgr.alert_notifier = schedule_alert
        from ...api.http.service.schedule_usage import run_observer as schedule_run_observer

        ap.scheduler_mgr.run_observer = schedule_run_observer(ap)
        await agent_run_orchestrator_inst.interaction_manager.store.cancel_orphaned_pending(set())

        ctrl = controller.Controller(ap)
        ap.ctrl = ctrl
        lap('finalize')
