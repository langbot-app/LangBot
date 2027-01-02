"""Workspace-scoped message aggregation and debounce support."""

from __future__ import annotations

import asyncio
import time
import typing
from dataclasses import dataclass, field

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.entities.builtin.platform.events as platform_events
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.provider.session as provider_session

from ..api.http.context import ExecutionContext
from ..core.task_boundary import create_detached_task, run_in_workspace_uow
from .pool import ExecutionContextMismatchError
from ..workspace.errors import WorkspaceError, WorkspaceInvariantError

if typing.TYPE_CHECKING:
    from ..core import app

MAX_BUFFER_MESSAGES = 10

AggregationKey = tuple[
    str,
    str,
    int,
    str,
    str | None,
    str,
    int | str | tuple[int | str, int | str],
    str | None,
]


@dataclass
class PendingMessage:
    """A pending message carrying its trusted execution scope."""

    execution_context: ExecutionContext
    bot_uuid: str
    launcher_type: provider_session.LauncherTypes
    launcher_id: int | str
    sender_id: int | str
    message_event: platform_events.MessageEvent
    message_chain: platform_message.MessageChain
    adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter
    pipeline_uuid: str | None
    routed_by_rule: bool = False
    variables: dict[str, typing.Any] | None = None
    route_id: str | None = None
    timestamp: float = field(default_factory=time.time)
    entry_query: typing.Any = None


@dataclass
class SessionBuffer:
    """Pending messages for one scoped aggregation key."""

    aggregation_key: AggregationKey
    execution_context: ExecutionContext
    messages: list[PendingMessage] = field(default_factory=list)
    timer_task: asyncio.Task | None = None
    last_message_time: float = field(default_factory=time.time)


class MessageAggregator:
    """Debounce consecutive messages without crossing Workspace boundaries."""

    ap: app.Application
    buffers: dict[AggregationKey, SessionBuffer]
    lock: asyncio.Lock

    def __init__(self, ap: app.Application):
        self.ap = ap
        self.buffers = {}
        self._delivering_timers: set[asyncio.Task[None]] = set()
        self._admissions: dict[asyncio.Task[None], tuple[AggregationKey, asyncio.Future[None]]] = {}
        self._buffer_counts_by_scope: dict[
            tuple[str, str, int],
            int,
        ] = {}
        self.lock = asyncio.Lock()
        concurrency = self.ap.instance_config.data.get('concurrency', {})
        self.max_buffers = max(int(concurrency.get('pending_queries', 1000)), 1)
        self.max_buffers_per_workspace = max(
            int(concurrency.get('pending_queries_per_workspace', 100)),
            1,
        )

    def _get_aggregation_key(
        self,
        execution_context: ExecutionContext,
        bot_uuid: str,
        launcher_type: provider_session.LauncherTypes,
        launcher_id: int | str,
        pipeline_uuid: str | None,
        route_id: str | None = None,
        *,
        sender_id: int | str,
    ) -> AggregationKey:
        """Build a key that cannot alias another Workspace, bot, or pipeline."""

        return (
            execution_context.instance_uuid,
            execution_context.workspace_uuid,
            execution_context.placement_generation,
            bot_uuid,
            pipeline_uuid,
            launcher_type.value,
            # A merged query replies to its first sender. Keep history shared
            # while coalescing consecutive messages only within one member.
            (launcher_id, sender_id) if launcher_type == provider_session.LauncherTypes.GROUP else launcher_id,
            route_id,
        )

    async def _get_aggregation_config(
        self,
        execution_context: ExecutionContext,
        pipeline_uuid: str | None,
        bot_uuid: str | None = None,
        route_id: str | None = None,
    ) -> tuple[bool, float]:
        """Return aggregation enablement and a clamped debounce delay.

        Aggregation is part of the message policy of the route the message
        matched; a message with no Messaging target is never aggregated.
        """

        default_enabled = False
        default_delay = 1.5

        if pipeline_uuid is None:
            return default_enabled, default_delay

        policy_mgr = getattr(self.ap, 'message_policy_mgr', None)
        if policy_mgr is None:
            return default_enabled, default_delay
        policy = policy_mgr.effective_policy(
            execution_context,
            bot_uuid,
            route_id=route_id,
            pipeline_uuid=pipeline_uuid,
        )
        aggregation_config = policy.get('trigger', {}).get('message-aggregation', {})
        enabled = aggregation_config.get('enabled', default_enabled)

        delay_raw = aggregation_config.get('delay', default_delay)
        try:
            delay = float(delay_raw)
        except (TypeError, ValueError):
            delay = default_delay

        return enabled, max(1.0, min(10.0, delay))

    async def add_message(
        self,
        bot_uuid: str,
        launcher_type: provider_session.LauncherTypes,
        launcher_id: int | str,
        sender_id: int | str,
        message_event: platform_events.MessageEvent,
        message_chain: platform_message.MessageChain,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        pipeline_uuid: str | None = None,
        routed_by_rule: bool = False,
        execution_context: ExecutionContext | None = None,
        variables: dict[str, typing.Any] | None = None,
        route_id: str | None = None,
    ) -> None:
        """Buffer or directly enqueue a message in its trusted Workspace."""

        execution_context = await self.ap.query_pool.resolve_execution_context(
            execution_context,
            bot_uuid=bot_uuid,
            pipeline_uuid=pipeline_uuid,
        )
        enabled, delay = await self._get_aggregation_config(
            execution_context,
            pipeline_uuid,
            bot_uuid=bot_uuid,
            route_id=route_id,
        )
        existing_query = getattr(message_event, '_entry_query', None)
        if variables or getattr(existing_query, '_workflow_admitted', False):
            enabled = False

        # Hand the in-flight execution chain to the queued query: the Pipeline
        # lane resumes the same chain, so one inbound event stays one chain
        # across the queue and the detached debounce task.
        from ..telemetry import execution as telemetry_execution

        handoff = telemetry_execution.handoff(self.ap)
        if handoff:
            variables = {**(variables or {}), **handoff}

        if not enabled:
            await self._enqueue_or_release(
                handoff,
                bot_uuid=bot_uuid,
                launcher_type=launcher_type,
                launcher_id=launcher_id,
                sender_id=sender_id,
                message_event=message_event,
                message_chain=message_chain,
                adapter=adapter,
                pipeline_uuid=pipeline_uuid,
                routed_by_rule=routed_by_rule,
                execution_context=execution_context,
                variables=variables,
                route_id=route_id,
            )
            return

        aggregation_key = self._get_aggregation_key(
            execution_context,
            bot_uuid,
            launcher_type,
            launcher_id,
            pipeline_uuid,
            route_id,
            sender_id=sender_id,
        )
        pending_msg = PendingMessage(
            entry_query=getattr(message_event, '_entry_query', None),
            execution_context=execution_context,
            bot_uuid=bot_uuid,
            launcher_type=launcher_type,
            launcher_id=launcher_id,
            sender_id=sender_id,
            message_event=message_event,
            message_chain=message_chain,
            adapter=adapter,
            pipeline_uuid=pipeline_uuid,
            routed_by_rule=routed_by_rule,
            variables=variables,
            route_id=route_id,
        )

        # Only a committed message may join the buffer or reset its timer.
        persistence = getattr(self.ap, 'persistence_mgr', None)
        factory = getattr(type(persistence), 'create_after_commit_gate', None)
        gate = factory(persistence) if callable(factory) else None
        if gate is not None:
            task = create_detached_task(
                self._admit_after_commit(gate, aggregation_key, pending_msg, delay),
                workspace_uuid=execution_context.workspace_uuid,
            )
            self._admissions[task] = (aggregation_key, gate)
            task.add_done_callback(self._admissions.pop)
            return

        if self._admissions:
            await self._wait_for_resolved(aggregation_key)
        await self._buffer_message(aggregation_key, pending_msg, delay)

    async def _wait_for_resolved(self, key: AggregationKey | None = None) -> None:
        # Never wait on the caller's own open transaction. A commit can have
        # resolved the gate before its detached task gets its first turn.
        ready = [
            task for task, (owner, gate) in self._admissions.items() if gate.done() and (key is None or key == owner)
        ]
        if ready:
            await asyncio.wait(ready)

    async def _admit_after_commit(
        self, gate: asyncio.Future[None], key: AggregationKey, message: PendingMessage, delay: float
    ) -> None:
        from ..telemetry import execution as telemetry_execution

        try:
            await gate
            await self._buffer_message(key, message, delay)
        except (asyncio.CancelledError, Exception) as exc:
            telemetry_execution.release_handoff(
                self.ap, message.variables, error=telemetry_execution.describe_exception(exc)
            )
            if message.entry_query is not None:
                await self.ap.query_pool.remove_query(message.entry_query)
            if isinstance(exc, asyncio.CancelledError):
                raise
            self.ap.logger.exception('Failed to admit a committed message for aggregation')

    async def _buffer_message(self, aggregation_key: AggregationKey, pending_msg: PendingMessage, delay: float) -> None:
        execution_context = pending_msg.execution_context
        force_flush = False
        bypass_aggregation = False
        async with self.lock:
            buffer = self.buffers.get(aggregation_key)
            if buffer is None:
                scope_key = (
                    execution_context.instance_uuid,
                    execution_context.workspace_uuid,
                    execution_context.placement_generation,
                )
                workspace_buffer_count = self._buffer_counts_by_scope.get(
                    scope_key,
                    0,
                )
                if len(self.buffers) >= self.max_buffers or workspace_buffer_count >= self.max_buffers_per_workspace:
                    bypass_aggregation = True
                else:
                    buffer = SessionBuffer(
                        aggregation_key=aggregation_key,
                        execution_context=execution_context,
                        messages=[pending_msg],
                    )
                    self.buffers[aggregation_key] = buffer
                    self._buffer_counts_by_scope[scope_key] = workspace_buffer_count + 1
            else:
                if buffer.execution_context != execution_context:
                    raise ExecutionContextMismatchError('Aggregation buffer ExecutionContext changed for the same key')
                if buffer.timer_task and not buffer.timer_task.done():
                    buffer.timer_task.cancel()
                buffer.messages.append(pending_msg)

            if not bypass_aggregation:
                buffer.last_message_time = time.time()
                if len(buffer.messages) >= MAX_BUFFER_MESSAGES:
                    force_flush = True
                else:
                    buffer.timer_task = create_detached_task(
                        self._delayed_flush(aggregation_key, delay, execution_context),
                        workspace_uuid=execution_context.workspace_uuid,
                    )

        if bypass_aggregation:
            await self._enqueue_pending(pending_msg)
            return

        if force_flush:
            await self._flush_buffer(aggregation_key, execution_context)

    async def _delayed_flush(
        self,
        aggregation_key: AggregationKey,
        delay: float,
        execution_context: ExecutionContext,
    ) -> None:
        """Flush after the debounce delay using the captured context."""

        try:
            await asyncio.sleep(delay)
            await run_in_workspace_uow(
                self.ap,
                execution_context.workspace_uuid,
                lambda: self._flush_buffer(aggregation_key, execution_context),
            )
        except asyncio.CancelledError:
            pass
        except WorkspaceError as exc:
            self.ap.logger.info(
                f'Dropped an aggregated message because its Workspace execution binding is stale: {exc}'
            )

    async def _flush_buffer(
        self,
        aggregation_key: AggregationKey,
        execution_context: ExecutionContext,
        *,
        expected_buffer: SessionBuffer | None = None,
    ) -> None:
        """Flush one buffer only when the captured scope still matches."""

        async with self.lock:
            buffer = self.buffers.get(aggregation_key)
            if buffer is None or (expected_buffer is not None and buffer is not expected_buffer):
                return
            if buffer.execution_context != execution_context:
                raise ExecutionContextMismatchError('Timer ExecutionContext does not match the aggregation buffer')
            # A drain owns this timer only once it has claimed the buffer.
            if buffer.timer_task is not None:
                if buffer.timer_task is asyncio.current_task():
                    # The buffer leaves the map before placement and queue I/O.
                    # Keep this timer visible until its transaction finishes.
                    self._delivering_timers.add(buffer.timer_task)
                    buffer.timer_task.add_done_callback(self._delivering_timers.discard)
                else:
                    buffer.timer_task.cancel()
            self.buffers.pop(aggregation_key)
            scope_key = aggregation_key[:3]
            scope_count = self._buffer_counts_by_scope.get(scope_key, 0)
            if scope_count <= 1:
                self._buffer_counts_by_scope.pop(scope_key, None)
            else:
                self._buffer_counts_by_scope[scope_key] = scope_count - 1

        if not buffer.messages:
            return

        from ..telemetry import execution as telemetry_execution

        try:
            message = buffer.messages[0] if len(buffer.messages) == 1 else self._merge_messages(buffer.messages)
            binding = await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
            if binding.instance_uuid != execution_context.instance_uuid:
                raise WorkspaceInvariantError('Aggregation buffer instance does not match the active Workspace binding')
        except BaseException as exc:
            for pending in buffer.messages:
                if pending.entry_query is not None:
                    await self.ap.query_pool.remove_query(pending.entry_query)
                telemetry_execution.release_handoff(
                    self.ap, pending.variables, error=telemetry_execution.describe_exception(exc)
                )
            raise
        # Events folded into the first message's query close as merged into it.
        merged_into = str((message.variables or {}).get(telemetry_execution.HANDOFF_EVENT_KEY) or '')
        for pending in buffer.messages[1:]:
            if pending.entry_query is not None:
                await self.ap.query_pool.remove_query(pending.entry_query)
            telemetry_execution.release_handoff(self.ap, pending.variables, merged_into=merged_into)
        await self._enqueue_pending(message)

    async def _enqueue_pending(self, message: PendingMessage) -> None:
        await self._enqueue_or_release(
            message.variables,
            bot_uuid=message.bot_uuid,
            launcher_type=message.launcher_type,
            launcher_id=message.launcher_id,
            sender_id=message.sender_id,
            message_event=message.message_event,
            message_chain=message.message_chain,
            adapter=message.adapter,
            pipeline_uuid=message.pipeline_uuid,
            routed_by_rule=message.routed_by_rule,
            execution_context=message.execution_context,
            variables=message.variables,
            route_id=message.route_id,
        )

    async def _enqueue_or_release(self, handoff, **query) -> None:
        """Enqueue a query; release its telemetry handoff if it never queues."""
        try:
            existing = getattr(query['message_event'], '_entry_query', None)
            if existing is None:
                await self.ap.query_pool.add_query(**query)
            else:
                existing.variables.update(query.get('variables') or {})
                existing.variables['_routed_by_rule'] = query['routed_by_rule']
                existing.message_chain = query['message_chain']
                existing.message_event.message_chain = existing.message_chain
                if getattr(existing, '_workflow_admitted', False):
                    existing.pipeline_uuid = query['pipeline_uuid']
                    object.__setattr__(existing, '_execution_context', query['execution_context'])
                await self.ap.query_pool.enqueue_registered(existing)
        except BaseException as exc:
            from ..telemetry import execution as telemetry_execution

            telemetry_execution.release_handoff(self.ap, handoff, error=telemetry_execution.describe_exception(exc))
            raise

    def _merge_messages(self, messages: list[PendingMessage]) -> PendingMessage:
        """Merge message chains after proving all messages share one scope."""

        if not messages:
            raise ValueError('At least one pending message is required')
        if len(messages) == 1:
            return messages[0]

        base_msg = messages[0]
        base_key = self._get_aggregation_key(
            base_msg.execution_context,
            base_msg.bot_uuid,
            base_msg.launcher_type,
            base_msg.launcher_id,
            base_msg.pipeline_uuid,
            base_msg.route_id,
            sender_id=base_msg.sender_id,
        )
        for message in messages[1:]:
            message_key = self._get_aggregation_key(
                message.execution_context,
                message.bot_uuid,
                message.launcher_type,
                message.launcher_id,
                message.pipeline_uuid,
                message.route_id,
                sender_id=message.sender_id,
            )
            if message_key != base_key or message.execution_context != base_msg.execution_context:
                raise ExecutionContextMismatchError('Cannot merge pending messages from different execution scopes')

        merged_chain = platform_message.MessageChain([])
        for index, message in enumerate(messages):
            if index > 0:
                merged_chain.append(platform_message.Plain(text='\n'))
            for component in message.message_chain:
                merged_chain.append(component)

        return PendingMessage(
            entry_query=base_msg.entry_query,
            execution_context=base_msg.execution_context,
            bot_uuid=base_msg.bot_uuid,
            launcher_type=base_msg.launcher_type,
            launcher_id=base_msg.launcher_id,
            sender_id=base_msg.sender_id,
            message_event=base_msg.message_event,
            message_chain=merged_chain,
            adapter=base_msg.adapter,
            pipeline_uuid=base_msg.pipeline_uuid,
            routed_by_rule=any(message.routed_by_rule for message in messages),
            variables=base_msg.variables,
            route_id=base_msg.route_id,
        )

    async def flush_all(self) -> None:
        """Flush all pending buffers without dropping their captured scopes."""

        await self._wait_for_resolved()
        async with self.lock:
            pending_buffers = list(self.buffers.values())
            delivering = self._delivering_timers.difference((asyncio.current_task(),))

        for buffer in pending_buffers:
            try:
                await self._flush_buffer(buffer.aggregation_key, buffer.execution_context, expected_buffer=buffer)
                # The debounce timer may already be delivering this batch.
                if buffer.timer_task is not None:
                    await asyncio.wait([buffer.timer_task])
                    if not buffer.timer_task.cancelled():
                        buffer.timer_task.result()
            except WorkspaceError as exc:
                self.ap.logger.info(
                    'Dropped an aggregated message during shutdown because its '
                    f'Workspace execution binding is stale: {exc}'
                )

        if delivering:
            # Cancelling a drain must not cancel a timer that owns its batch.
            await asyncio.wait(delivering)
            for task in delivering:
                if not task.cancelled():
                    task.result()
