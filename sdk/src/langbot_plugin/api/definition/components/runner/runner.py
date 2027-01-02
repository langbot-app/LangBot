"""Unified plugin Runner supporting streamed execution and typed event handlers."""

from __future__ import annotations

import asyncio
import inspect
from contextlib import aclosing, suppress
from typing import Any, AsyncGenerator

from langbot_plugin.api.definition.components.base import BaseComponent
from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
from langbot_plugin.api.entities.builtin.runner.session_controls import (
    SessionReply,
    SessionRequest,
)
from langbot_plugin.api.entities.builtin.runner.result import RunnerResult
from langbot_plugin.api.entities.builtin.platform.events import EBAEvent
from langbot_plugin.api.proxies.runner.api import RunnerAPIProxy
from langbot_plugin.api.proxies.runner.tracing import _TracedRunAPI
from langbot_plugin.api.proxies.invocation import (
    bind_invocation,
    current_binding,
    current_config,
)


class Runner(BaseComponent):
    """One execution contract for Agent engines and event-driven plugin logic.

    Override run(ctx), or register typed callbacks in initialize(). Both styles
    receive the same invocation context and use the same result transport.
    """

    __kind__ = "Runner"

    def __init__(self):
        super().__init__()
        self._plugin_runtime_handler = None
        self._plugin_config: dict[str, Any] = {}
        self._plugin_identity: str | None = None
        self.registered_handlers: dict[type[EBAEvent], list] = {}

    def bind_runtime(
        self, *, plugin_runtime_handler, plugin_config=None, plugin_identity=None
    ):
        self._plugin_runtime_handler = plugin_runtime_handler
        self._plugin_config = dict(plugin_config or {})
        self._plugin_identity = plugin_identity

    def get_plugin_config(self) -> dict[str, Any]:
        scoped = current_config(self._plugin_runtime_handler)
        if scoped is not None:
            return dict(scoped)
        return dict(self._plugin_config)

    @property
    def plugin_identity(self) -> str | None:
        return self._plugin_identity

    def get_run_api(self, ctx: RunnerContext) -> RunnerAPIProxy:
        """Construct an API explicitly bound to this invocation."""
        if self._plugin_runtime_handler is None:
            raise RuntimeError("Runner runtime is not bound")
        return RunnerAPIProxy(
            ctx=ctx, plugin_runtime_handler=self._plugin_runtime_handler
        )

    @classmethod
    def get_config_schema(cls) -> list[dict[str, Any]]:
        return []

    def handler(self, event_type: type[EBAEvent]):
        """Register a typed callback; declare supported events in the manifest."""
        if not isinstance(event_type, type) or not issubclass(event_type, EBAEvent):
            raise TypeError("Runner handlers require platform event types")

        def decorator(callback):
            self.registered_handlers.setdefault(event_type, []).append(callback)
            return callback

        return decorator

    async def run(self, ctx: RunnerContext):
        """Default execution dispatches a typed event; override for custom engines."""
        event = ctx.platform_event
        callbacks = self.registered_handlers.get(
            type(event)
        ) or self.registered_handlers.get(EBAEvent)
        if not callbacks:
            raise ValueError(f"No handler registered for {ctx.event.event_type}")
        for callback in callbacks:
            await callback(ctx)

    async def manage_session(
        self, ctx: RunnerContext, request: SessionRequest
    ) -> SessionReply:
        """Optional private session controls. Never dispatch an unsupported request as a prompt."""
        raise NotImplementedError("Session management is unavailable")

    async def invoke(self, ctx: RunnerContext) -> AsyncGenerator[RunnerResult, None]:
        """Execute with per-invocation APIs, tracing, cancellation and completion."""
        if ctx._api is not None:
            raise RuntimeError("Runner context is already active")
        if ctx.is_scheduled:
            task = ctx.get_scheduled_task()
            if task is None:
                yield RunnerResult.run_failed(
                    ctx.run_id,
                    error="Missing or invalid scheduled task.",
                    code="runner.invalid_schedule",
                    retryable=False,
                )
                return
            # Freeze the legacy Host projection before commands, files or model calls.
            ctx.context.scheduled_task = task
        results: asyncio.Queue[RunnerResult] = asyncio.Queue(maxsize=256)
        ctx._api = _TracedRunAPI(self.get_run_api(ctx), ctx.run_id, results)
        ctx._results = results

        async def events():
            terminal = None
            if ctx.session_control is not None:
                request = ctx.session_control
                reply = SessionReply.model_validate(
                    await self.manage_session(ctx, request)
                )
                if request.operation == "describe" and reply.changes:
                    raise ValueError("Session discovery is read-only")
                result = RunnerResult.run_completed(ctx.run_id)
                result.data["session_control"] = reply.model_dump(mode="json")
                yield result
                return
            execution = self.run(ctx)
            if hasattr(execution, "__aiter__"):
                try:
                    async for result in execution:
                        if not isinstance(result, RunnerResult):
                            raise TypeError("Runner must yield RunnerResult objects")
                        if result.run_id != ctx.run_id:
                            raise ValueError(
                                "Runner result belongs to a different invocation"
                            )
                        if result.type in {
                            "run.completed",
                            "run.failed",
                            "run.cancelled",
                        }:
                            terminal = result
                            break
                        yield result
                finally:
                    close = getattr(execution, "aclose", None)
                    if close is not None:
                        await close()
            elif inspect.isawaitable(execution):
                value = await execution
                if value is not None:
                    raise TypeError("Coroutine Runner.run must return None")
            else:
                raise TypeError("Runner.run must be async")
            # A generator may fail during cleanup. Finish cleanup before delivery.
            yield terminal or RunnerResult.run_completed(ctx.run_id)

        async def execute_bound():
            scoped_config = current_config(self._plugin_runtime_handler)
            with bind_invocation(
                self._plugin_runtime_handler,
                ctx.api,
                config=(
                    self._plugin_config if scoped_config is None else scoped_config
                ),
                binding=current_binding(self._plugin_runtime_handler),
            ):
                async with aclosing(events()) as stream:
                    async for result in stream:
                        # A chat Runner can select its first file after streaming
                        # the answer. Preserve those deltas for the final message.
                        if ctx._files is None and not (
                            result.type == "message.delta"
                            and ctx.delivery.automatic_reply
                            and ctx.context.available_apis.run_outputs
                            and ctx.context.available_apis.output_reply is True
                        ):
                            await results.put(result)
                            continue
                        async with aclosing(
                            ctx.files._finish(result, stream)
                        ) as outgoing:
                            async for frame in outgoing:
                                await results.put(frame)
                        return

        task = asyncio.create_task(execute_bound())
        next_result = None
        try:
            while not task.done():
                next_result = asyncio.create_task(results.get())
                done, _ = await asyncio.wait(
                    {task, next_result}, return_when=asyncio.FIRST_COMPLETED
                )
                if next_result in done:
                    yield next_result.result()
                    next_result = None
                else:
                    next_result.cancel()
                    with suppress(asyncio.CancelledError):
                        await next_result
                    next_result = None
            while not results.empty():
                yield results.get_nowait()
            await task
        finally:
            for pending in (next_result, task):
                if pending is not None:
                    pending.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await pending
            if ctx._files is not None:
                ctx._files._close()
                ctx._files = None
            ctx._api = None
            ctx._results = None
