from __future__ import annotations

import dataclasses
import typing
import traceback
import asyncio
import contextlib
import copy

import sqlalchemy

from ..core import app
from ..utils import perf
from ..plugin.message_received import message_received_event
from . import entities as pipeline_entities
from ..entity.persistence import pipeline as persistence_pipeline
from . import stage
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.provider.message as provider_message
from ..utils import importutil
from ..api.http.authz import WorkspaceRequiredError
from ..api.http.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext
from ..workspace.errors import WorkspaceError, WorkspaceInvariantError
from .binding_guard import (
    anext_tracking_suspension,
    await_tracking_suspension,
    ensure_execution_binding_active,
    ensure_execution_binding_scope,
    execution_binding_scope,
    invalidate_execution_binding_lease,
)
from .config_coercion import coerce_pipeline_config
from .pool import get_query_execution_context
from ..i18n import language_scope, t
from ..i18n.workspace import get_workspace_language
from ..message_policy.manager import MessagePolicyManager
from ..agent.runner.config_resolver import RunnerConfigResolver
from .extension_preferences import normalize_extension_preferences

import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query

from . import (
    resprule,
    bansess,
    cntfilter,
    process,
    longtext,
    respback,
    wrapper,
    preproc,
    ratelimit,
    speech,
)

importutil.import_modules_in_pkgs(
    [
        resprule,
        bansess,
        cntfilter,
        process,
        longtext,
        respback,
        wrapper,
        preproc,
        ratelimit,
        speech,
    ]
)

_LOCAL_NON_MUTATING_STAGE_CLASSES: frozenset[type[stage.PipelineStage]] = frozenset(
    {
        resprule.resprule.GroupRespondRuleCheckStage,
        bansess.bansess.BanSessionCheckStage,
        speech.speech.SpeechRecognitionStage,
        speech.speech.TextToSpeechStage,
        cntfilter.cntfilter.ContentFilterStage,
        ratelimit.daily_quota.DailyMessageQuota,
        ratelimit.ratelimit.RateLimit,
        longtext.longtext.LongTextProcessStage,
    }
)
_PROCESSOR_STAGE_CLASS: type[stage.PipelineStage] = process.process.Processor
_RESPONSE_WRAPPER_STAGE_CLASS: type[stage.PipelineStage] = wrapper.wrapper.ResponseWrapper


class StageInstContainer:
    """阶段实例容器"""

    inst_name: str

    inst: stage.PipelineStage

    def __init__(self, inst_name: str, inst: stage.PipelineStage):
        self.inst_name = inst_name
        self.inst = inst


class RuntimePipeline:
    """运行时流水线"""

    ap: app.Application
    persisted_config: dict[str, typing.Any] | None = None

    pipeline_entity: persistence_pipeline.LegacyPipeline
    """流水线实体"""

    stage_containers: list[StageInstContainer]
    """阶段实例容器"""

    bound_plugins: list[str] | None
    """绑定到此流水线的插件列表（格式：author/plugin_name），None表示启用所有"""

    bound_mcp_servers: list[str] | None
    """绑定到此流水线的MCP服务器列表（格式：uuid），None表示启用所有"""

    enable_all_plugins: bool
    """是否启用所有插件"""

    enable_all_mcp_servers: bool
    """是否启用所有MCP服务器"""

    execution_context: ExecutionContext

    workspace_uuid: str

    placement_generation: int

    def __init__(
        self,
        ap: app.Application,
        pipeline_entity: persistence_pipeline.LegacyPipeline,
        stage_containers: list[StageInstContainer],
        execution_context: ExecutionContext,
        persisted_config: dict[str, typing.Any] | None = None,
    ):
        if not isinstance(execution_context, ExecutionContext):
            raise WorkspaceRequiredError('RuntimePipeline requires an ExecutionContext')
        if not execution_context.instance_uuid.strip() or not execution_context.workspace_uuid.strip():
            raise WorkspaceRequiredError('RuntimePipeline requires an instance and Workspace')
        if execution_context.placement_generation <= 0:
            raise WorkspaceRequiredError('RuntimePipeline requires a positive placement generation')
        if pipeline_entity.workspace_uuid != execution_context.workspace_uuid:
            raise WorkspaceRequiredError('RuntimePipeline entity Workspace does not match its ExecutionContext')
        if execution_context.pipeline_uuid not in (None, pipeline_entity.uuid):
            raise WorkspaceRequiredError('RuntimePipeline UUID does not match its ExecutionContext')

        self.ap = ap
        self.pipeline_entity = pipeline_entity
        self.persisted_config = copy.deepcopy(persisted_config) if isinstance(persisted_config, dict) else None
        self.stage_containers = stage_containers
        self.execution_context = dataclasses.replace(
            execution_context,
            pipeline_uuid=pipeline_entity.uuid,
        )
        self.workspace_uuid = self.execution_context.workspace_uuid
        self.placement_generation = self.execution_context.placement_generation

        # Extract bound plugins and MCP servers from extensions_preferences
        extensions_prefs = normalize_extension_preferences(pipeline_entity.extensions_preferences)
        self.enable_all_plugins = extensions_prefs['enable_all_plugins'] is True
        self.enable_all_mcp_servers = extensions_prefs['enable_all_mcp_servers'] is True
        self.workspace_operations = extensions_prefs.get('workspace_operations', [])
        self.allowed_platform_tools = extensions_prefs.get('allowed_platform_tools', [])
        self.allow_reminders = extensions_prefs.get('allow_reminders', True)
        pipeline_config = pipeline_entity.config or {}
        runner_config: dict[str, typing.Any] = {}
        runner_id = RunnerConfigResolver.resolve_runner_id(pipeline_config)
        if runner_id:
            resolved = RunnerConfigResolver.resolve_runner_config(pipeline_config, runner_id)
            if isinstance(resolved, dict):
                runner_config = resolved
        self.mcp_resource_attachments = runner_config.get(
            'mcp-resources',
            extensions_prefs['mcp_resources'],
        )
        self.mcp_resource_agent_read_enabled = (
            runner_config.get(
                'mcp-resource-agent-read-enabled',
                extensions_prefs['mcp_resource_agent_read_enabled'],
            )
            is True
        )

        if self.enable_all_plugins:
            # None indicates to use all available plugins
            self.bound_plugins = None
        else:
            self.bound_plugins = [f'{plugin["author"]}/{plugin["name"]}' for plugin in extensions_prefs['plugins']]

        if self.enable_all_mcp_servers:
            # None indicates to use all available MCP servers
            self.bound_mcp_servers = None
        else:
            self.bound_mcp_servers = extensions_prefs['mcp_servers']

    async def _assert_execution_active(
        self,
        query: pipeline_query.Query | None = None,
        *,
        force: bool = False,
    ) -> ExecutionContext:
        """Fail closed when this runtime or query belongs to a stale placement."""

        execution_context = self.execution_context if query is None else get_query_execution_context(query)
        if (
            execution_context.instance_uuid != self.execution_context.instance_uuid
            or execution_context.workspace_uuid != self.workspace_uuid
            or execution_context.placement_generation != self.placement_generation
            or execution_context.pipeline_uuid != self.pipeline_entity.uuid
        ):
            raise WorkspaceInvariantError('Query execution scope does not match RuntimePipeline')
        return await ensure_execution_binding_active(
            self.ap,
            execution_context,
            require_instance_match=True,
            instance_mismatch_message='RuntimePipeline instance does not match the active Workspace binding',
            force=force,
        )

    def _is_local_non_mutating_stage(self, stage_inst: stage.PipelineStage) -> bool:
        stage_cls = type(stage_inst)
        if stage_cls not in _LOCAL_NON_MUTATING_STAGE_CLASSES:
            return False
        if stage_cls is ratelimit.daily_quota.DailyMessageQuota:
            return getattr(getattr(self.ap, 'deployment', None), 'mode', None) != 'cloud'
        policy_mgr = getattr(self.ap, 'message_policy_mgr', None)
        if policy_mgr is not None and not isinstance(policy_mgr, MessagePolicyManager):
            return False
        return True

    async def run(self, query: pipeline_query.Query):
        with ensure_execution_binding_scope():
            if (
                query.instance_uuid != self.execution_context.instance_uuid
                or query.workspace_uuid != self.workspace_uuid
                or query.placement_generation != self.placement_generation
                or query.pipeline_uuid != self.pipeline_entity.uuid
            ):
                raise WorkspaceRequiredError('Query execution scope does not match RuntimePipeline')
            await self._assert_execution_active(query)
            # The message policy of the route this message matched is laid over the
            # Messaging config, so stages and plugins read it under the legacy keys.
            invalidate_execution_binding_lease()
            if isinstance(self.persisted_config, dict):
                object.__setattr__(query, '_raw_pipeline_config', copy.deepcopy(self.persisted_config))
            policy = await self.ap.message_policy_mgr.bind_query(query, self.pipeline_entity.config)
            # Store bound plugins and MCP servers in query for filtering
            query.variables['_pipeline_bound_plugins'] = self.bound_plugins
            invalidate_execution_binding_lease()
            if policy is await self.ap.message_policy_mgr.neutral_runtime():
                # No bot policy (debug chat, pipeline.run): there is no bot plugin
                # selection, so the Chat's plugin list keeps choosing the listeners.
                object.__setattr__(query, '_listener_plugins', self.bound_plugins)
            query.variables['_pipeline_bound_mcp_servers'] = self.bound_mcp_servers
            query.variables['_pipeline_mcp_resource_attachments'] = self.mcp_resource_attachments
            query.variables['_pipeline_mcp_resource_agent_read_enabled'] = self.mcp_resource_agent_read_enabled
            query.variables['_pipeline_workspace_operations'] = self.workspace_operations
            query.variables['_pipeline_allowed_platform_tools'] = self.allowed_platform_tools
            query.variables['_pipeline_allow_reminders'] = self.allow_reminders
            # Telemetry: the bindings this lane runs with. None means "all enabled",
            # which the *_all flags make explicit in the chain record.
            try:
                from ..telemetry import resources as telemetry_resources

                telemetry_resources.note_pipeline(
                    plugins=self.bound_plugins,
                    plugins_all=self.enable_all_plugins,
                    mcp_servers=self.bound_mcp_servers,
                    mcp_all=self.enable_all_mcp_servers,
                )
            except Exception:
                pass

            # Record query start for monitoring
            try:
                # Get bot name from bot_uuid
                bot_name = 'WebChat'
                if query.bot_uuid:
                    try:
                        invalidate_execution_binding_lease()
                        bot = await self.ap.bot_service.get_bot(
                            query.workspace_uuid,
                            query.bot_uuid,
                            include_secret=False,
                        )
                        if bot:
                            bot_name = bot.get('name', 'Unknown')
                    except Exception:
                        pass

                # Store for later use in process_query
                query.variables['_monitoring_bot_name'] = bot_name
                query.variables['_monitoring_pipeline_name'] = self.pipeline_entity.name
            except Exception as e:
                self.ap.logger.error(f'Failed to prepare monitoring data: {e}')
            finally:
                invalidate_execution_binding_lease()

            invalidate_execution_binding_lease()
            await self.process_query(query)

    async def deliver_runner_result(self, query: pipeline_query.Query, result: provider_message.Message) -> None:
        """Use the configured post-processing stages for an explicitly recovered Runner."""
        processors = [
            index for index, stage in enumerate(self.stage_containers) if stage.inst_name == 'MessageProcessor'
        ]
        if len(processors) != 1:
            raise ValueError('Runner recovery requires exactly one MessageProcessor stage')
        with execution_binding_scope():
            await self._assert_execution_active(query)
            query.resp_messages.append(result)
            await self._execute_from_stage(processors[0] + 1, query)

    async def _check_output(self, query: pipeline_query.Query, result: pipeline_entities.StageProcessResult):
        """检查输出"""
        if result.user_notice or result.debug_notice or result.console_notice or result.error_notice:
            await self._assert_execution_active(query)
        if result.user_notice:
            if result.structured_error and '_cli_run_status' in query.variables:
                query.variables['_cli_run_error'] = result.structured_error
            invalidate_execution_binding_lease()
            policy = await self.ap.message_policy_mgr.for_query(query)
            result.user_notice = policy.build_notice(query.message_event, result.user_notice)

            async def before_send() -> None:
                await self._assert_execution_active(query, force=True)
                invalidate_execution_binding_lease()

            reply_options = {}
            if result.structured_error:
                from ..platform.sources.websocket_adapter import WebSocketAdapter

                if isinstance(query.adapter, WebSocketAdapter):
                    reply_options['error'] = result.structured_error
            try:
                invalidate_execution_binding_lease()
                await policy.send_notice(
                    query,
                    result.user_notice,
                    before_send=before_send,
                    reply_options=reply_options,
                    is_final=True if result.result_type == pipeline_entities.ResultType.INTERRUPT else None,
                )
            finally:
                invalidate_execution_binding_lease()
        if result.debug_notice:
            self.ap.logger.debug(result.debug_notice)
        if result.console_notice:
            self.ap.logger.info(result.console_notice)
        if result.error_notice:
            self.ap.logger.error(result.error_notice)
            # Mark query as having error
            query.variables['_monitoring_has_error'] = True
            # The lane reports failures as a value instead of raising, so record the
            # reason here: without it the uploaded trace would not explain the break.
            detail = str(result.error_notice)
            if result.debug_notice and str(result.debug_notice).strip() not in detail:
                detail = f'{detail}\n{result.debug_notice}'
            self._record_lane_failure(query, detail)
            # Record error to monitoring system
            try:
                await self._assert_execution_active(query)
                bot_name = query.variables.get('_monitoring_bot_name', 'Unknown')
                pipeline_name = query.variables.get('_monitoring_pipeline_name', 'Unknown')
                message_id = query.variables.get('_monitoring_message_id', '')
                session_id = f'{query.launcher_type.value if hasattr(query.launcher_type, "value") else query.launcher_type}_{query.launcher_id}'

                # Update message status to error
                if message_id:
                    try:
                        invalidate_execution_binding_lease()
                        await self.ap.monitoring_service.update_message_status(
                            get_query_execution_context(query),
                            message_id=message_id,
                            status='error',
                            level='error',
                        )
                    finally:
                        invalidate_execution_binding_lease()

                # Record error log
                try:
                    invalidate_execution_binding_lease()
                    await self.ap.monitoring_service.record_error(
                        get_query_execution_context(query),
                        bot_id=query.bot_uuid or 'unknown',
                        bot_name=bot_name,
                        pipeline_id=self.pipeline_entity.uuid,
                        pipeline_name=pipeline_name,
                        error_type=result.structured_error['error_code']
                        if result.structured_error
                        else 'PipelineError',
                        error_message=result.error_notice,
                        session_id=session_id,
                        stack_trace=result.debug_notice if result.debug_notice else None,
                        message_id=message_id,
                    )
                finally:
                    invalidate_execution_binding_lease()
            except Exception as e:
                self.ap.logger.error(f'Failed to record error to monitoring: {e}')
            finally:
                invalidate_execution_binding_lease()

    async def _mark_stage_interrupt(self, query: pipeline_query.Query, stage_name: str) -> None:
        """Make rule-based drops visible: log them and attribute them in monitoring."""
        from .monitoring_helper import FILTER_STAGES, mark_stage_interrupt

        if stage_name not in FILTER_STAGES:
            return
        session = f'{getattr(query.launcher_type, "value", query.launcher_type)}_{query.launcher_id}'
        self.ap.logger.info(f'Query {query.query_id} ({session}) stopped by pipeline stage {stage_name}')
        mark_stage_interrupt(query, stage_name)
        from ..message_policy import manager, schema

        runtime = manager.get_query_policy(query)
        if runtime is None or not runtime.bot_uuid:
            return
        bot = self.ap.platform_mgr.find_runtime_bot(get_query_execution_context(query), runtime.bot_uuid)
        if bot is None:
            return
        route = manager.select_route(
            bot.bot_entity.event_bindings, route_id=runtime.route_id, pipeline_uuid=query.pipeline_uuid
        )
        item = {
            'BanSessionCheckStage': 'trigger.access-control',
            'GroupRespondRuleCheckStage': 'trigger.group-respond-rules',
            'RequireRateLimitOccupancy': 'safety.rate-limit',
            'PreContentFilterStage': 'safety.content-filter',
            'PostContentFilterStage': 'safety.content-filter',
        }[stage_name]
        item = query.variables.get('_policy_filter_item', item)
        reason = schema.drop_reason(runtime.bot_uuid, route, item)
        query.variables['message_policy_drop'] = reason
        ingress = getattr(query, '_policy_ingress_id', None)
        if ingress:
            try:
                invalidate_execution_binding_lease()
                await self.ap.monitoring_service.record_policy_event(
                    get_query_execution_context(query),
                    ingress,
                    {
                        'type': 'admission',
                        'reason': reason,
                        'policy_layer': reason.split(':', 1)[0],
                        'policy_item': item.split('.', 1)[1],
                    },
                )
            finally:
                invalidate_execution_binding_lease()
        try:
            invalidate_execution_binding_lease()
            await bot._record_event_route_trace(
                event_type='message.received',
                binding=route,
                target_type='pipeline',
                target_uuid=query.pipeline_uuid,
                status='discarded',
                failure_code='message_policy',
                details={'policy_layer': reason.split(':', 1)[0], 'policy_item': item.split('.', 1)[1]},
                text=reason,
                reason=reason,
            )
        finally:
            invalidate_execution_binding_lease()

    async def _execute_from_stage(
        self,
        stage_index: int,
        query: pipeline_query.Query,
    ):
        """从指定阶段开始执行，实现了责任链模式和基于生成器的阶段分叉功能。

        如何看懂这里为什么这么写？
        去问 GPT-4:
            Q1: 现在有一个责任链，其中有多个stage，query对象在其中传递，stage.process可能返回Result也有可能返回typing.AsyncGenerator[Result, None]，
                如果返回的是生成器，需要挨个生成result，检查是否result中是否要求继续，如果要求继续就进行下一个stage。如果此次生成器产生的result处理完了，就继续生成下一个result，
                调用后续的stage，直到该生成器全部生成完。责任链中可能有多个stage会返回生成器
            Q2: 不是这样的，你可能理解有误。如果我们责任链上有这些Stage：

                A B C D E F G

                如果所有的stage都返回Result，且所有Result都要求继续，那么执行顺序是：

                A B C D E F G

                现在假设C返回的是AsyncGenerator，那么执行顺序是：

                A B C D E F G C D E F G C D E F G ...
            Q3: 但是如果不止一个stage会返回生成器呢？
        """
        i = stage_index

        with ensure_execution_binding_scope():
            await self._execute_from_stage_in_scope(i, query)

    async def _close_stage_generator(self, iterator: typing.AsyncIterator) -> None:
        aclose = getattr(iterator, 'aclose', None)
        if aclose is None or getattr(iterator, 'ag_frame', True) is None:
            # Exhausted or already closed: nothing would run, keep the binding lease.
            return
        invalidate_execution_binding_lease()
        try:
            await aclose()
        except Exception:
            # Never let cleanup replace the error that ended the stage.
            self.ap.logger.warning('Failed to close pipeline stage generator', exc_info=True)
        finally:
            invalidate_execution_binding_lease()

    async def _execute_from_stage_in_scope(
        self,
        stage_index: int,
        query: pipeline_query.Query,
    ):
        i = stage_index

        while i < len(self.stage_containers):
            await self._assert_execution_active(query)
            stage_container = self.stage_containers[i]
            stage_inst = stage_container.inst
            is_local_stage = self._is_local_non_mutating_stage(stage_inst)
            is_processor_stage = type(stage_inst) is _PROCESSOR_STAGE_CLASS
            is_response_wrapper_stage = type(stage_inst) is _RESPONSE_WRAPPER_STAGE_CLASS

            if getattr(query, '_workflow_admitted', False) and stage_container.inst_name in {
                'BanSessionCheckStage',
                'GroupRespondRuleCheckStage',
                'RequireRateLimitOccupancy',
                'ReleaseRateLimitOccupancy',
                'PreContentFilterStage',
            }:
                i += 1
                continue

            query.current_stage_name = stage_container.inst_name  # 标记到 Query 对象里

            try:
                result = stage_inst.process(query, stage_container.inst_name)
            except BaseException:
                invalidate_execution_binding_lease()
                raise

            if isinstance(result, typing.Coroutine):
                if is_local_stage or is_processor_stage:
                    try:
                        with perf.span('pipeline.stage', operation=stage_container.inst_name):
                            result, suspended = await await_tracking_suspension(result)
                    except BaseException:
                        invalidate_execution_binding_lease()
                        raise
                    if suspended:
                        invalidate_execution_binding_lease()
                else:
                    try:
                        invalidate_execution_binding_lease()
                        with perf.span('pipeline.stage', operation=stage_container.inst_name):
                            result = await result
                    finally:
                        invalidate_execution_binding_lease()
            elif not is_response_wrapper_stage and not is_local_stage:
                invalidate_execution_binding_lease()

            if isinstance(result, pipeline_entities.StageProcessResult):  # 直接返回结果
                self.ap.logger.debug(
                    f'Stage {stage_container.inst_name} processed query {query.query_id} res {result.result_type}'
                )
                await self._check_output(query, result)

                if result.result_type == pipeline_entities.ResultType.INTERRUPT:
                    self.ap.logger.debug(f'Stage {stage_container.inst_name} interrupted query {query.query_id}')
                    await self._mark_stage_interrupt(query, stage_container.inst_name)
                    break
                elif result.result_type == pipeline_entities.ResultType.CONTINUE:
                    query = result.new_query
            elif isinstance(result, typing.AsyncGenerator):  # 生成器
                self.ap.logger.debug(f'Stage {stage_container.inst_name} processed query {query.query_id} gen')

                iterator = result.__aiter__()
                try:
                    while True:
                        await self._assert_execution_active(query)
                        if is_response_wrapper_stage:
                            try:
                                with perf.span('pipeline.stage', operation=stage_container.inst_name):
                                    has_item, sub_result, suspended = await anext_tracking_suspension(iterator)
                            except BaseException:
                                invalidate_execution_binding_lease()
                                raise
                            if has_item or suspended:
                                invalidate_execution_binding_lease()
                            if not has_item:
                                break
                        else:
                            try:
                                invalidate_execution_binding_lease()
                                with perf.span('pipeline.stage', operation=stage_container.inst_name):
                                    sub_result = await anext(iterator)
                            except StopAsyncIteration:
                                invalidate_execution_binding_lease()
                                break
                            finally:
                                invalidate_execution_binding_lease()
                        self.ap.logger.debug(
                            f'Stage {stage_container.inst_name} processed query {query.query_id} res {sub_result.result_type}'
                        )
                        await self._check_output(query, sub_result)

                        if sub_result.result_type == pipeline_entities.ResultType.INTERRUPT:
                            self.ap.logger.debug(
                                f'Stage {stage_container.inst_name} interrupted query {query.query_id}'
                            )
                            await self._mark_stage_interrupt(query, stage_container.inst_name)
                            break
                        elif sub_result.result_type == pipeline_entities.ResultType.CONTINUE:
                            query = sub_result.new_query
                            await self._execute_from_stage_in_scope(i + 1, query)
                finally:
                    # Close the stage generator here, in this task and context. If a
                    # later stage raises (e.g. a send failure) or the stage interrupts,
                    # an unclosed generator is left to garbage collection, whose
                    # finalizer closes each nested generator in its own detached task;
                    # those tasks race ("aclose(): asynchronous generator is already
                    # running") and run the Agent cleanup outside the query's context.
                    await self._close_stage_generator(iterator)
                break

            i += 1

        await self._assert_execution_active(query)

    @staticmethod
    def _synthetic_origin(query: pipeline_query.Query) -> str:
        """Origin of a lane that starts without an inbound platform event."""
        try:
            variables = getattr(query, 'variables', None)
            declared = str(variables.get('_telemetry_origin') or '').strip() if isinstance(variables, dict) else ''
        except Exception:
            declared = ''
        if declared in ('webui', 'api'):
            return declared
        adapter = getattr(query, 'adapter', None)
        if adapter is not None and adapter.__class__.__name__ == 'WebSocketAdapter':
            # WebChat and the CLI diagnostic surface both speak through the
            # WebSocket proxy adapter; the CLI marks itself in its variables.
            try:
                variables = getattr(query, 'variables', None)
                if isinstance(variables, dict) and '_cli_run_status' in variables:
                    return 'api'
            except Exception:
                pass
            return 'webui'
        return 'api'

    @staticmethod
    def _synthetic_event_type(query: pipeline_query.Query) -> str:
        """Event type of the virtual inbound event a synthetic lane stands for."""
        event = getattr(query, 'message_event', None)
        event_type = str(getattr(event, 'type', None) or '').strip()
        return event_type[:160] or 'message.received'

    async def process_query(self, query: pipeline_query.Query):
        from langbot_plugin.utils.log import log_scope

        workspace_uuid = getattr(query, 'workspace_uuid', None) or getattr(self, 'workspace_uuid', '')
        invalidate_execution_binding_lease()
        language = await get_workspace_language(self.ap, workspace_uuid)
        with (
            log_scope(trace=getattr(query, '_message_log_trace', None), workspace=workspace_uuid),
            language_scope(language),
            perf.span('pipeline.process'),
        ):
            return await self._process_query_with_language(query)

    async def _process_query_with_language(self, query: pipeline_query.Query):
        from ..telemetry import trace as trace_mod
        from ..telemetry.execution import HANDOFF_EVENT_KEY, HANDOFF_SUPPRESSED_KEY, describe_exception, ingress
        from ..telemetry.execution import record as record_execution
        from ..telemetry.execution import resume as resume_execution
        from ..telemetry.platform import processing_mode
        from ..telemetry.trace import stage_scope

        token = processing_mode.set('pipeline')
        variables = query.variables if isinstance(getattr(query, 'variables', None), dict) else {}
        # A query queued by a platform route continues the chain the inbound
        # event opened (see ``telemetry.execution.handoff``); a lane with no
        # inbound platform event in flight (WebChat, WebUI debug, HTTP pipeline
        # run) synthesizes its virtual inbound event, so every execution starts
        # at an event boundary and the Runner is never the trace origin.
        suppressed = bool(variables.get(HANDOFF_SUPPRESSED_KEY))
        handed_off = bool(variables.get(HANDOFF_EVENT_KEY))
        execution_id = (
            variables.get(HANDOFF_EVENT_KEY)
            or str(getattr(query, 'query_uuid', '') or '').strip()
            or str(query.query_id)
        )
        try:
            with contextlib.ExitStack() as stack:
                if suppressed:
                    # The event was discarded by its route: keep side effects local.
                    stack.enter_context(trace_mod.suppress_reporting())
                resumed = stack.enter_context(resume_execution(self.ap, variables)) if handed_off else None
                if resumed is None:
                    synthesizing = trace_mod.current() is None and not handed_off
                    stack.enter_context(
                        ingress(
                            self.ap,
                            'completed',
                            getattr(self, 'execution_context', None),
                            execution_id=execution_id,
                            debug=synthesizing,
                            origin=self._synthetic_origin(query) if synthesizing else 'platform',
                            synthetic_event=self._synthetic_event_type(query) if synthesizing else '',
                        )
                    )
                # The lane is its own workflow step: acknowledgements and replies it
                # sends directly, and the runner it drives, hang under this node.
                # When the lane runs under a platform route the node nests there.
                with stage_scope() as node:
                    lane_outcome = 'success'
                    lane_error = ''
                    self._note_adapter_on_trace(query)
                    try:
                        from ..platform.processing_indicator import processing_indicator

                        async with processing_indicator(
                            query.adapter, query.launcher_type.value.lower(), query.launcher_id
                        ):
                            return await self._process_query(query)
                    except asyncio.CancelledError:
                        lane_outcome = 'cancelled'
                        lane_error = 'cancelled'
                        user_requested = (query.variables or {}).get('_runner_cancel_reason') == 'stop_command'
                        await self._finalize_cancelled_response(query, user_visible=user_requested)
                        if user_requested:
                            return
                        raise
                    except BaseException as exc:
                        lane_outcome = 'failed'
                        lane_error = describe_exception(exc)
                        raise
                    finally:
                        try:
                            lane_has_error = bool(
                                (getattr(query, 'variables', None) or {}).get('_monitoring_has_error')
                            )
                        except Exception:
                            lane_has_error = False
                        if lane_outcome == 'success' and lane_has_error:
                            # The lane reported the failure as a value, not an exception.
                            lane_outcome = 'failed'
                        if lane_outcome == 'failed' and not lane_error:
                            state = trace_mod.current()
                            lane_error = (state.failure_reason or state.first_error) if state is not None else ''
                        runner_id = self._engaged_runner()
                        record_execution(
                            self.ap,
                            getattr(self, 'execution_context', None),
                            family='pipeline',
                            operation='run',
                            mode='pipeline',
                            runner=runner_id,
                            outcome=lane_outcome,
                            error=lane_error,
                            node=node,
                        )
        finally:
            processing_mode.reset(token)

    async def _finalize_cancelled_response(
        self,
        query: pipeline_query.Query,
        *,
        user_visible: bool,
    ) -> None:
        """Close the originating platform response after an active run is cancelled."""

        last_chunk = next(
            (
                item
                for item in reversed(getattr(query, 'resp_messages', []) or [])
                if isinstance(item, provider_message.MessageChunk)
            ),
            None,
        )
        text = t('Task was cancelled') if user_visible else ''
        if not user_visible and last_chunk is not None:
            text = str(getattr(last_chunk, 'all_content', None) or getattr(last_chunk, 'content', None) or '')
        message = platform_message.MessageChain([platform_message.Plain(text=text)])
        quote_origin = query.pipeline_config.get('output', {}).get('misc', {}).get('quote-origin', False)
        try:
            invalidate_execution_binding_lease()
            if (
                await query.adapter.is_stream_output_supported()
                and last_chunk is not None
                and last_chunk.resp_message_id
            ):
                chunk = provider_message.MessageChunk(
                    role='assistant',
                    content=text,
                    all_content=text,
                    resp_message_id=last_chunk.resp_message_id,
                    msg_sequence=int(getattr(last_chunk, 'msg_sequence', 0) or 0) + 1,
                    is_final=True,
                )
                invalidate_execution_binding_lease()
                await query.adapter.reply_message_chunk(
                    message_source=query.message_event,
                    bot_message=chunk,
                    message=message,
                    quote_origin=quote_origin,
                    is_final=True,
                )
            elif user_visible:
                invalidate_execution_binding_lease()
                await query.adapter.reply_message(
                    message_source=query.message_event,
                    message=message,
                    quote_origin=quote_origin,
                )
        except Exception as exc:
            self.ap.logger.warning('Failed to finalize cancelled platform response: %s', exc)
        finally:
            invalidate_execution_binding_lease()

    async def _process_query(self, query: pipeline_query.Query):
        """Close monitoring on every exit, including cancellation and plugin veto."""
        from .monitoring_helper import MonitoringHelper

        status = 'error'
        finished_id = None
        try:
            invalidate_execution_binding_lease()
            finished_id = await self._process_query_body(query)
            if not query.variables.get('_monitoring_has_error'):
                status = 'success'
        finally:
            invalidate_execution_binding_lease()
            try:
                message_id = query.variables.get('_monitoring_message_id', '')
                if message_id and message_id != finished_id:
                    # Never bypass the placement fence to repair a stale execution.
                    async with asyncio.timeout(2):
                        await self._assert_execution_active(query)
                    try:
                        invalidate_execution_binding_lease()
                        await MonitoringHelper.finish_query(self.ap, query, message_id, status)
                    finally:
                        invalidate_execution_binding_lease()
            except Exception as exc:
                self.ap.logger.error(f'Failed to finalize query {query.query_id}: {exc}')
            finally:
                await self.ap.query_pool.remove_query(query)

    async def _process_query_body(self, query: pipeline_query.Query) -> str | None:
        """Return the message already finalized on a normal exit."""
        invalidate_execution_binding_lease()
        await self._assert_execution_active(query)
        # Get monitoring metadata
        bot_name = query.variables.get('_monitoring_bot_name', 'Unknown')
        pipeline_name = query.variables.get('_monitoring_pipeline_name', 'Unknown')

        # Get runner name from pipeline config
        runner_name = None
        if query.pipeline_config:
            runner_name = RunnerConfigResolver.resolve_runner_id(query.pipeline_config)

        # Record query start and store message_id
        finished_id = None
        message_id = ''
        try:
            from . import monitoring_helper

            try:
                invalidate_execution_binding_lease()
                message_id = await monitoring_helper.MonitoringHelper.record_query_start(
                    ap=self.ap,
                    query=query,
                    bot_id=query.bot_uuid or 'unknown',
                    bot_name=bot_name,
                    pipeline_id=self.pipeline_entity.uuid,
                    pipeline_name=pipeline_name,
                    runner_name=runner_name,
                )
            finally:
                invalidate_execution_binding_lease()
            # Store message_id in query variables for LLM call monitoring
            query.variables['_monitoring_message_id'] = message_id
            # Notify adapter so it can map platform-specific IDs to monitoring message ID
            if hasattr(query.adapter, 'on_monitoring_message_created'):
                await self._assert_execution_active(query)
                try:
                    invalidate_execution_binding_lease()
                    await query.adapter.on_monitoring_message_created(query, message_id)
                finally:
                    invalidate_execution_binding_lease()
        except Exception as e:
            self.ap.logger.error(f'Failed to record query start: {e}')

        try:
            if not getattr(query, '_message_received_dispatched', False):
                await self._assert_execution_active(query)
                try:
                    invalidate_execution_binding_lease()
                    ctx = await self.ap.plugin_connector.emit_event(
                        message_received_event(query),
                        getattr(query, '_listener_plugins', query.variables.get('_pipeline_bound_plugins')),
                    )
                finally:
                    invalidate_execution_binding_lease()
                await self._assert_execution_active(query)
                if ctx.is_prevented_default():
                    monitoring_helper.mark_plugin_handled(query, ctx)
                    return
                query.message_chain = ctx.event.message_chain
                query.message_event.message_chain = query.message_chain

            self.ap.logger.debug(f'Processing query {query.query_id}')

            await self._execute_from_stage(0, query)
            if '_cli_run_status' in query.variables:
                query.variables['_cli_run_status'] = (
                    'failed' if query.variables.get('_monitoring_has_error') else 'completed'
                )

            # Record query success only if no error occurred during processing
            if not query.variables.get('_monitoring_has_error', False):
                if message_id:
                    try:
                        async with asyncio.timeout(2):
                            await self._assert_execution_active(query)
                        invalidate_execution_binding_lease()
                        await monitoring_helper.MonitoringHelper.finish_query(
                            self.ap, query, message_id, 'success', save_variables=True
                        )
                        finished_id = message_id
                    except Exception as e:
                        self.ap.logger.error(f'Failed to record query success: {e}')
                    finally:
                        invalidate_execution_binding_lease()

                # Record bot response message
                if getattr(query, 'resp_message_chain', None) or getattr(query, 'resp_messages', None):
                    try:
                        await self._assert_execution_active(query)
                        invalidate_execution_binding_lease()
                        await monitoring_helper.MonitoringHelper.record_query_response(
                            ap=self.ap,
                            query=query,
                            bot_id=query.bot_uuid or 'unknown',
                            bot_name=bot_name,
                            pipeline_id=self.pipeline_entity.uuid,
                            pipeline_name=pipeline_name,
                            runner_name=runner_name,
                        )
                    except Exception as e:
                        self.ap.logger.error(f'Failed to record query response: {e}')
                    finally:
                        invalidate_execution_binding_lease()

        except WorkspaceError as e:
            query.variables['_monitoring_has_error'] = True
            self.ap.logger.info(f'Dropped query {query.query_id} because its Workspace execution binding is stale: {e}')
            from ..telemetry.execution import describe_exception

            self._record_lane_failure(query, describe_exception(e))
        except Exception as e:
            query.variables['_monitoring_has_error'] = True
            inst_name = query.current_stage_name if query.current_stage_name else 'unknown'
            self.ap.logger.error(f'Error processing query {query.query_id} stage={inst_name} : {e}')
            self.ap.logger.error(f'Traceback: {traceback.format_exc()}')
            # The lane itself broke: land the reason on the execution trace so the
            # chain is uploaded even though the error never became a StageProcessResult.
            from ..telemetry.execution import describe_exception

            self._record_lane_failure(query, describe_exception(e))

            # Record query error
            try:
                from . import monitoring_helper

                invalidate_execution_binding_lease()
                await self._assert_execution_active(query)
                invalidate_execution_binding_lease()
                await monitoring_helper.MonitoringHelper.record_query_error(
                    ap=self.ap,
                    query=query,
                    bot_id=query.bot_uuid or 'unknown',
                    bot_name=bot_name,
                    pipeline_id=self.pipeline_entity.uuid,
                    pipeline_name=pipeline_name,
                    error=e,
                    runner_name=runner_name,
                )
            except Exception as me:
                self.ap.logger.error(f'Failed to record query error: {me}')
            finally:
                invalidate_execution_binding_lease()

        finally:
            self.ap.logger.debug(f'Query {query.query_id} processed')
        return finished_id

    @staticmethod
    def _note_adapter_on_trace(query: pipeline_query.Query) -> None:
        """Attach the platform adapter the lane serves, whichever handler runs.

        Command queries never reach the chat handler, which used to be the only
        place that named the adapter on the chain.
        """
        try:
            from ..telemetry.trace import current as current_trace

            state = current_trace()
            adapter = getattr(query, 'adapter', None)
            if state is not None and adapter is not None and not state.adapter:
                state.adapter = adapter.__class__.__name__
        except Exception:
            pass

    @staticmethod
    def _engaged_runner() -> str:
        """The Runner this chain actually handed work to; '' when none ran.

        The Pipeline configuration always names a Runner, but a command or a
        lane that broke before the chat handler never engaged it.
        """
        try:
            from ..telemetry.trace import current as current_trace

            state = current_trace()
            return (state.runner or '') if state is not None else ''
        except Exception:
            return ''

    def _record_lane_failure(self, query: pipeline_query.Query, reason: str) -> None:
        """Land one failed ``runner/execute`` stage on the owning execution trace."""
        try:
            from ..telemetry.execution import record as record_execution
            from ..telemetry.trace import current as current_trace
            from ..telemetry.trace import stage_scope

            detail = reason or 'pipeline_lane_failed'
            state = current_trace()
            # The runner orchestrator already lands its own failed ``runner/execute``
            # node when the break happens inside a runner; in that case only carry the
            # reason over instead of repeating the node on the chain.
            already_recorded = bool(state is not None and state.runner_failed)
            if not already_recorded:
                # The lane failure is its own workflow step, hanging under whatever
                # step routed into it (or a root when nothing did).
                with stage_scope() as node:
                    record_execution(
                        self.ap,
                        getattr(self, 'execution_context', None),
                        family='runner',
                        operation='execute',
                        mode='pipeline',
                        runner=self._engaged_runner(),
                        outcome='failed',
                        error=detail,
                        node=node,
                    )
                state = current_trace()
            if state is not None:
                state.mark_failure(detail)
        except Exception:
            pass


class PipelineManager:
    """流水线管理器"""

    ap: app.Application

    pipelines: list[RuntimePipeline]

    stage_dict: dict[str, type[stage.PipelineStage]]

    def __init__(self, ap: app.Application):
        self.ap = ap
        self._pipelines_by_key: dict[
            tuple[str, str, str],
            RuntimePipeline,
        ] = {}
        self._pipeline_keys_by_scope: dict[
            tuple[str, str],
            set[tuple[str, str, str]],
        ] = {}
        self._scope_generations: dict[tuple[str, str], int] = {}

    @property
    def pipelines(self) -> list[RuntimePipeline]:
        """Compatibility view over the indexed runtime pipeline registry."""

        return list(self._pipelines_by_key.values())

    @pipelines.setter
    def pipelines(self, pipelines: list[RuntimePipeline]) -> None:
        self._pipelines_by_key = {}
        self._pipeline_keys_by_scope = {}
        for pipeline in pipelines:
            context = pipeline.execution_context
            pipeline_uuid = (
                getattr(getattr(pipeline, 'pipeline_entity', None), 'uuid', None) or context.pipeline_uuid or ''
            )
            key = (
                context.instance_uuid,
                pipeline.workspace_uuid,
                pipeline_uuid,
            )
            self._pipelines_by_key[key] = pipeline
            self._pipeline_keys_by_scope.setdefault(key[:2], set()).add(key)

    def _observe_execution_context(self, context: ExecutionContext) -> None:
        scope = (context.instance_uuid, context.workspace_uuid)
        previous_generation = self._scope_generations.get(scope)
        if previous_generation is not None and context.placement_generation < previous_generation:
            raise WorkspaceInvariantError('Pipeline runtime placement generation rolled back')
        if previous_generation == context.placement_generation:
            return
        if previous_generation is not None:
            for key in self._pipeline_keys_by_scope.pop(scope, ()):
                self._pipelines_by_key.pop(key, None)
        self._scope_generations[scope] = context.placement_generation

    async def initialize(self):
        self.stage_dict = {name: cls for name, cls in stage.preregistered_stages.items()}

        await self.load_pipelines_from_db()

    async def load_pipelines_from_db(self):
        self.ap.logger.info('Loading pipelines from db...')

        self._pipelines_by_key = {}
        self._pipeline_keys_by_scope = {}
        self._scope_generations = {}
        list_bindings = getattr(self.ap.workspace_service, 'list_active_execution_bindings', None)
        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        cloud_runtime = getattr(getattr(self.ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
        if cloud_runtime:
            if not callable(list_bindings) or not callable(tenant_uow):
                raise RuntimeError('Cloud pipeline loading requires explicit instance discovery and tenant UoWs')
            for binding in await list_bindings():
                async with tenant_uow(binding.workspace_uuid):
                    result = await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.select(persistence_pipeline.LegacyPipeline)
                        .where(persistence_pipeline.LegacyPipeline.workspace_uuid == binding.workspace_uuid)
                        .order_by(persistence_pipeline.LegacyPipeline.uuid)
                    )
                    for pipeline in result.all():
                        await self.load_pipeline(
                            ExecutionContext(
                                instance_uuid=binding.instance_uuid,
                                workspace_uuid=binding.workspace_uuid,
                                placement_generation=binding.placement_generation,
                                pipeline_uuid=pipeline.uuid,
                                trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
                            ),
                            pipeline,
                            _binding_validated=True,
                        )
            return

        # Compatibility path for isolated manager tests and older embedders.
        result = await self.ap.persistence_mgr.execute_async(sqlalchemy.select(persistence_pipeline.LegacyPipeline))

        pipelines = result.all()

        # load pipelines
        for pipeline in pipelines:
            binding = await self.ap.workspace_service.get_execution_binding(pipeline.workspace_uuid)
            await self.load_pipeline(
                ExecutionContext(
                    instance_uuid=binding.instance_uuid,
                    workspace_uuid=binding.workspace_uuid,
                    placement_generation=binding.placement_generation,
                    pipeline_uuid=pipeline.uuid,
                    trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
                ),
                pipeline,
            )

    @staticmethod
    def _normalize_execution_context(
        context: ExecutionContext | RequestContext,
        pipeline_uuid: str,
    ) -> ExecutionContext:
        if isinstance(context, RequestContext):
            return ExecutionContext.from_request(context, pipeline_uuid=pipeline_uuid)
        if not isinstance(context, ExecutionContext):
            raise WorkspaceRequiredError('Pipeline runtime operations require an ExecutionContext')
        if not context.instance_uuid.strip() or not context.workspace_uuid.strip():
            raise WorkspaceRequiredError('Pipeline runtime operations require an instance and Workspace')
        if context.placement_generation <= 0:
            raise WorkspaceRequiredError('Pipeline runtime operations require a positive placement generation')
        if context.pipeline_uuid not in (None, pipeline_uuid):
            raise WorkspaceRequiredError('Pipeline UUID does not match its ExecutionContext')
        return dataclasses.replace(context, pipeline_uuid=pipeline_uuid)

    async def load_pipeline(
        self,
        context: ExecutionContext | RequestContext,
        pipeline_entity,
        *,
        _binding_validated: bool = False,
    ):
        candidate = await self.prepare_pipeline(context, pipeline_entity, _binding_validated=_binding_validated)
        self.publish_pipeline(candidate)

    async def prepare_pipeline(
        self,
        context: ExecutionContext | RequestContext,
        pipeline_entity: persistence_pipeline.LegacyPipeline
        | sqlalchemy.Row[persistence_pipeline.LegacyPipeline]
        | dict,
        *,
        _binding_validated: bool = False,
    ):
        if isinstance(pipeline_entity, sqlalchemy.Row):
            pipeline_entity = persistence_pipeline.LegacyPipeline(**pipeline_entity._mapping)
        elif isinstance(pipeline_entity, dict):
            pipeline_entity = persistence_pipeline.LegacyPipeline(**pipeline_entity)

        execution_context = self._normalize_execution_context(context, pipeline_entity.uuid)
        if pipeline_entity.workspace_uuid != execution_context.workspace_uuid:
            raise WorkspaceRequiredError('Pipeline entity Workspace does not match its runtime context')
        if not _binding_validated:
            await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
        persisted_config = copy.deepcopy(pipeline_entity.config) if isinstance(pipeline_entity.config, dict) else None
        coerce_pipeline_config(
            pipeline_entity.config,
            getattr(self.ap, 'pipeline_config_meta_ai', {'name': 'ai', 'stages': []}),
            getattr(self.ap, 'pipeline_config_meta_speech', {'name': 'speech', 'stages': []}),
            getattr(self.ap, 'pipeline_config_meta_output', {'name': 'output', 'stages': []}),
        )

        # initialize stage containers according to pipeline_entity.stages
        stage_containers: list[StageInstContainer] = []
        stages = list(pipeline_entity.stages)
        if 'RequireDailyMessageQuota' not in stages:
            # Stored pipelines predate this stage: meter right before the
            # rate limiter (or the processor). Pipelines that never reach a
            # processor have nothing to meter.
            index = next(
                (stages.index(name) for name in ('RequireRateLimitOccupancy', 'MessageProcessor') if name in stages),
                None,
            )
            if index is not None:
                stages.insert(index, 'RequireDailyMessageQuota')
        for stage_name in stages:
            if stage_name not in self.stage_dict:
                self.ap.logger.warning(f'Pipeline stage {stage_name} is not registered; skipping')
                continue
            stage_containers.append(StageInstContainer(inst_name=stage_name, inst=self.stage_dict[stage_name](self.ap)))

        for stage_container in stage_containers:
            await stage_container.inst.initialize(pipeline_entity.config)

        # Stage initialization can yield while a Workspace is being moved.
        # Revalidate before publishing the runtime assembled above.
        if not _binding_validated:
            await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
        return RuntimePipeline(
            self.ap,
            pipeline_entity,
            stage_containers,
            execution_context,
            persisted_config=persisted_config,
        )

    def publish_pipeline(self, runtime_pipeline: RuntimePipeline) -> None:
        """Publish a prepared candidate without yielding.

        Callers preparing before a database commit must recheck the committed
        source and execution binding before invoking this synchronous seam.
        """
        execution_context = runtime_pipeline.execution_context
        self._observe_execution_context(execution_context)
        key = (
            execution_context.instance_uuid,
            execution_context.workspace_uuid,
            runtime_pipeline.pipeline_entity.uuid,
        )
        self._pipelines_by_key[key] = runtime_pipeline
        self._pipeline_keys_by_scope.setdefault(key[:2], set()).add(key)

    async def get_pipeline_by_uuid(
        self,
        context: ExecutionContext | RequestContext,
        uuid: str,
    ) -> RuntimePipeline | None:
        execution_context = self._normalize_execution_context(context, uuid)
        await ensure_execution_binding_active(
            self.ap,
            execution_context,
            require_instance_match=False,
        )
        self._observe_execution_context(execution_context)
        key = (
            execution_context.instance_uuid,
            execution_context.workspace_uuid,
            uuid,
        )
        pipeline = self._pipelines_by_key.get(key)
        if pipeline is not None and pipeline.placement_generation == execution_context.placement_generation:
            return pipeline
        if not self._pipeline_keys_by_scope.get(key[:2]):
            self._scope_generations.pop(
                (execution_context.instance_uuid, execution_context.workspace_uuid),
                None,
            )
        return None

    async def remove_pipeline(
        self,
        context: ExecutionContext | RequestContext,
        uuid: str,
    ) -> None:
        execution_context = self._normalize_execution_context(context, uuid)
        await self.ap.workspace_service.get_execution_binding(
            execution_context.workspace_uuid,
            expected_generation=execution_context.placement_generation,
        )
        self._observe_execution_context(execution_context)
        key = (
            execution_context.instance_uuid,
            execution_context.workspace_uuid,
            uuid,
        )
        if self._pipelines_by_key.pop(key, None) is not None:
            scope_keys = self._pipeline_keys_by_scope.get(key[:2])
            if scope_keys is not None:
                scope_keys.discard(key)
                if not scope_keys:
                    self._pipeline_keys_by_scope.pop(key[:2], None)
                    self._scope_generations.pop(key[:2], None)
            return
