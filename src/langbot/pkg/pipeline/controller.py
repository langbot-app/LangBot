from __future__ import annotations

import asyncio
import contextlib
import copy
import traceback

from ..core import app
from ..core import entities as core_entities
from ..persistence.replica_coordination import (
    LEASE_KIND_SESSION_TURN,
    ReplicaLeaseGrant,
    build_session_lease_key,
)
from ..persistence.session_summary_contract import conversation_scope
from ..provider.session.sessionmgr import SessionCacheFullError
from ..utils import perf
from ..workspace.errors import WorkspaceError

import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
from .binding_guard import ensure_execution_binding_active, execution_binding_scope
from .command_text import command_name_from_chain
from .pool import get_query_execution_context
from .process.command_settings import get_bot_command_settings


class Controller:
    """总控制器"""

    ap: app.Application

    semaphore: asyncio.Semaphore = None
    """请求并发控制信号量"""

    def __init__(self, ap: app.Application):
        self.ap = ap
        self.semaphore = asyncio.Semaphore(self.ap.instance_config.data['concurrency']['pipeline'])

    async def _command_name(self, query: pipeline_query.Query) -> str | None:
        """Return a command name while ignoring non-text platform components."""

        cmd_enable, cmd_prefixes = await get_bot_command_settings(self.ap, query)
        if not cmd_enable:
            return None
        return command_name_from_chain(
            getattr(query, 'message_chain', None),
            sorted(cmd_prefixes, key=len, reverse=True),
        )

    async def _assert_query_execution_active(
        self,
        query: pipeline_query.Query,
    ):
        """Revalidate a queued query immediately before runtime work starts."""

        execution_context = get_query_execution_context(query)
        return await ensure_execution_binding_active(
            self.ap,
            execution_context,
            require_instance_match=True,
            instance_mismatch_message='Queued query instance does not match the active Workspace binding',
            force=True,
        )

    async def _try_claim_steering_before_session_slot(
        self,
        query: pipeline_query.Query,
    ) -> bool:
        """Offer follow-up input to an active Runner before it queues."""

        try:
            pipeline_uuid = query.pipeline_uuid
            if not pipeline_uuid:
                return False
            execution_context = get_query_execution_context(query)
            pipeline = await self.ap.pipeline_mgr.get_pipeline_by_uuid(
                execution_context,
                pipeline_uuid,
            )
            if pipeline is None:
                return False
            query.session = await self.ap.sess_mgr.get_session(query)
            # Same view the stage chain gets: Messaging config with the message
            # policy of the matched route laid over it.
            await self.ap.message_policy_mgr.bind_query(query, pipeline.pipeline_entity.config)
            query.variables['_pipeline_bound_plugins'] = pipeline.bound_plugins
            query.variables['_pipeline_bound_mcp_servers'] = pipeline.bound_mcp_servers
            query.variables['_pipeline_workspace_operations'] = getattr(pipeline, 'workspace_operations', [])
            query.variables['_pipeline_allowed_platform_tools'] = getattr(pipeline, 'allowed_platform_tools', [])
            query.variables['_pipeline_allow_reminders'] = getattr(pipeline, 'allow_reminders', True)
            command = await self._command_name(query)
            if getattr(getattr(query, 'launcher_type', None), 'value', None) == 'group':
                from .resprule.resprule import GroupRespondRuleCheckStage
                from .entities import ResultType

                candidate = copy.copy(query)
                candidate.message_chain = query.message_chain.model_copy(deep=True)
                candidate.variables = dict(query.variables)
                gate = GroupRespondRuleCheckStage(self.ap)
                await gate.initialize(query.pipeline_config)
                result = await gate.process(candidate, 'GroupRespondRuleCheckStage')
                random_key = '_group_response_random_draw'
                if random_key in candidate.variables:
                    query.variables[random_key] = candidate.variables[random_key]
                if result.result_type == ResultType.INTERRUPT:
                    return False
                query = candidate
                command = await self._command_name(query)
            if command:
                # Commands must reach CommandHandler after the active run releases
                # the session slot. They must never become Runner steering input.
                return False
            return await self.ap.agent_run_orchestrator.try_claim_steering_from_query(query)
        except Exception as exc:
            self.ap.logger.warning(
                f'Failed to claim query {query.query_id} as steering input: {exc}',
                exc_info=True,
            )
            return False

    def _replica_coordinator(self):
        return getattr(self.ap, 'replica_coordinator', None)

    @staticmethod
    def _replica_session_key(query: pipeline_query.Query) -> str | None:
        execution_context = get_query_execution_context(query)
        bot_uuid = getattr(query, 'bot_uuid', None)
        if not isinstance(bot_uuid, str) or not bot_uuid.strip():
            return None
        return build_session_lease_key(
            execution_context.workspace_uuid,
            bot_uuid,
            conversation_scope(query),
        )

    async def _process_query(
        self,
        selected_query: pipeline_query.Query,
        *,
        selected_session=None,
        global_slot_reserved: bool = False,
        replica_session_lease: ReplicaLeaseGrant | None = None,
    ) -> None:
        """Run one selected query and always release its scheduling slot."""

        coordinator = self._replica_coordinator() if replica_session_lease is not None else None
        try:
            queued_context = get_query_execution_context(selected_query)

            async def run_scoped_query() -> None:
                with execution_binding_scope():
                    execution_context = await self._assert_query_execution_active(selected_query)
                    pipeline_uuid = selected_query.pipeline_uuid

                    if pipeline_uuid:
                        pipeline = await self.ap.pipeline_mgr.get_pipeline_by_uuid(
                            execution_context,
                            pipeline_uuid,
                        )
                        if pipeline:
                            await pipeline.run(selected_query)
                        else:
                            self.ap.logger.warning(
                                f'Pipeline {pipeline_uuid} not found for query {selected_query.query_id}, query dropped'
                            )
                    else:
                        self.ap.logger.warning(f'No pipeline_uuid for query {selected_query.query_id}, query dropped')

            async def run_with_replica_lease() -> None:
                if coordinator is None or replica_session_lease is None:
                    await run_scoped_query()
                    return
                current_task = asyncio.current_task()
                async with coordinator.maintain_lease(
                    replica_session_lease,
                    on_lost=(current_task.cancel if current_task is not None else None),
                ) as held:
                    try:
                        await run_scoped_query()
                    except asyncio.CancelledError:
                        if held.lost:
                            self.ap.logger.warning(
                                f'Fenced query {selected_query.query_id} after losing replica session lease '
                                f'{held.resource_key} (token={held.fencing_token})'
                            )
                            return
                        raise

            tenant_scope = getattr(self.ap.persistence_mgr, 'tenant_scope', None)
            cloud_runtime = getattr(getattr(self.ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
            if cloud_runtime:
                if not callable(tenant_scope):
                    raise RuntimeError('Cloud query processing requires an explicit tenant scope')
                async with tenant_scope(queued_context.workspace_uuid):
                    await run_with_replica_lease()
            else:
                await run_with_replica_lease()
        except WorkspaceError as exc:
            self.ap.logger.info(
                f'Dropped query {selected_query.query_id} because its Workspace execution binding is stale: {exc}'
            )
        finally:
            # A query that never reached its Pipeline lane still closes the
            # execution chain it was handed off from.
            self._settle_telemetry_handoff(selected_query, 'Query dropped before its Pipeline ran')
            try:
                try:
                    await self.ap.query_pool.remove_query(selected_query)
                finally:
                    async with self.ap.query_pool:
                        session = selected_session or await self.ap.sess_mgr.get_session(selected_query)
                        try:
                            session._semaphore.release()
                        finally:
                            self.ap.query_pool.condition.notify_all()
            finally:
                if global_slot_reserved:
                    self.semaphore.release()

    def _settle_telemetry_handoff(self, query, error: str = '', *, merged: bool = False) -> None:
        try:
            from ..telemetry import execution as telemetry_execution

            telemetry_execution.release_handoff(
                self.ap,
                getattr(query, 'variables', None),
                error='' if merged else error,
                merged_into='' if merged else None,
            )
        except Exception:
            pass

    async def _drop_selected_query(
        self,
        selected_query,
        selected_session,
        *,
        replica_session_lease: ReplicaLeaseGrant | None = None,
    ) -> None:
        """Undo scheduler ownership when work cannot be handed to a task."""

        self._settle_telemetry_handoff(selected_query, 'Query dropped before its Pipeline ran')
        coordinator = self._replica_coordinator() if replica_session_lease is not None else None
        try:
            await self.ap.query_pool.remove_query(selected_query)
        finally:
            try:
                if coordinator is not None and replica_session_lease is not None:
                    await coordinator.release_lease(replica_session_lease)
            finally:
                async with self.ap.query_pool:
                    selected_session._semaphore.release()
                    self.ap.query_pool.condition.notify_all()

    async def consumer(self):
        """事件处理循环"""
        while True:
            try:
                selected_query: pipeline_query.Query = None
                selected_session = None
                selected_replica_lease: ReplicaLeaseGrant | None = None
                claimed_steering_query: pipeline_query.Query = None
                remote_contended = False
                coordinator = self._replica_coordinator()
                use_replica_leases = coordinator is not None and coordinator.enabled

                # 取请求
                async with self.ap.query_pool:
                    queries: list[pipeline_query.Query] = self.ap.query_pool.queries

                    for query in queries:
                        try:
                            session = self.ap.sess_mgr.get_scheduling_session(query)
                        except SessionCacheFullError:
                            # Leave this query queued. Cached sessions may still have free slots.
                            continue

                        if session._semaphore.locked():
                            if await self._try_claim_steering_before_session_slot(query):
                                claimed_steering_query = query
                                break
                            continue

                        if not session._semaphore.locked():
                            candidate_lease: ReplicaLeaseGrant | None = None
                            if use_replica_leases and coordinator is not None:
                                session_key = self._replica_session_key(query)
                                if session_key is not None:
                                    candidate_lease = await coordinator.try_acquire_lease(
                                        LEASE_KIND_SESSION_TURN,
                                        session_key,
                                    )
                                    if candidate_lease is None:
                                        remote_contended = True
                                        if await self._try_claim_steering_before_session_slot(query):
                                            claimed_steering_query = query
                                            break
                                        continue
                            selected_query = query
                            selected_session = session
                            selected_replica_lease = candidate_lease
                            await session._semaphore.acquire()
                            self.ap.query_pool.mark_query_running_locked(query)
                            # Only log when actually selecting a query
                            self.ap.logger.debug(f'Selected query {query.query_id} for processing')

                            break

                    if claimed_steering_query is not None:
                        # The message steered an active run instead of starting one.
                        self._settle_telemetry_handoff(claimed_steering_query, merged=True)
                        self.ap.query_pool.remove_query_locked(claimed_steering_query)
                        self.ap.query_pool.condition.notify_all()
                        continue
                    if selected_query is None:  # 没找到 说明：没有请求 或者 所有query对应的session都已达到并发上限
                        wait_timeout = (
                            coordinator.config.session_wait_poll_seconds
                            if remote_contended and coordinator is not None
                            else None
                        )
                        if wait_timeout is not None:
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(
                                    self.ap.query_pool.condition.wait(),
                                    timeout=wait_timeout,
                                )
                        else:
                            await self.ap.query_pool.condition.wait()
                        continue

                if selected_query:
                    try:
                        # Reserve global capacity before creating the task.
                        # At most one selected query is held by this consumer
                        # while all pipeline slots are busy.
                        trace_id = getattr(selected_query, '_message_log_trace', None)
                        perf.record('pipeline.queue', getattr(selected_query, '_perf_enqueued', 0), trace_id=trace_id)
                        with perf.span('pipeline.slot', trace_id=trace_id):
                            await self.semaphore.acquire()
                    except asyncio.CancelledError:
                        await self._drop_selected_query(
                            selected_query,
                            selected_session,
                            replica_session_lease=selected_replica_lease,
                        )
                        raise

                    execution_context = get_query_execution_context(selected_query)
                    process_coro = self._process_query(
                        selected_query,
                        selected_session=selected_session,
                        global_slot_reserved=True,
                        replica_session_lease=selected_replica_lease,
                    )
                    try:
                        self.ap.task_mgr.create_task(
                            process_coro,
                            kind='query',
                            name=f'query-{selected_query.query_id}',
                            scopes=[
                                core_entities.LifecycleControlScope.APPLICATION,
                                core_entities.LifecycleControlScope.PLATFORM,
                            ],
                            instance_uuid=execution_context.instance_uuid,
                            workspace_uuid=execution_context.workspace_uuid,
                            placement_generation=execution_context.placement_generation,
                        )
                    except Exception:
                        process_coro.close()
                        self.semaphore.release()
                        await self._drop_selected_query(
                            selected_query,
                            selected_session,
                            replica_session_lease=selected_replica_lease,
                        )
                        raise

            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.ap.logger.error(f'控制器循环出错: {e}')
                self.ap.logger.error(f'Traceback: {traceback.format_exc()}')
                # A persistent external failure must not turn this recovery
                # loop into a CPU spin.
                await asyncio.sleep(1)

    async def run(self):
        """运行控制器"""
        await self.consumer()
