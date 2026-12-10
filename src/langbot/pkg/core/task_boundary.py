from __future__ import annotations

import asyncio
import contextvars
import typing

from ..utils import bounded_executor


T = typing.TypeVar('T')


def create_detached_task(
    coro: typing.Coroutine[typing.Any, typing.Any, T],
    *,
    loop: asyncio.AbstractEventLoop | None = None,
    name: str | None = None,
    after_commit_manager: typing.Any | None = None,
    workspace_uuid: str | None = None,
) -> asyncio.Task[T]:
    """Create a task that inherits no request-local ContextVars.

    A normal ``asyncio.create_task`` copies the caller's context.  That is
    unsafe for work which outlives an HTTP request because it can copy the
    request's active database transaction or trusted tenant scope into a
    different asyncio task. Detached work must receive durable identity such
    as ``ExecutionContext`` through explicit arguments and establish its own
    tenant scope or unit of work whenever it accesses persistence.
    """

    task_loop = loop or asyncio.get_running_loop()
    gate: asyncio.Future[None] | None = None
    # Inspect the type so dynamic Mock/AsyncMock attributes do not turn into a
    # fake gate in lightweight tests or embedders.
    gate_factory = getattr(type(after_commit_manager), 'create_after_commit_gate', None)
    if callable(gate_factory):
        gate = gate_factory(after_commit_manager)
    context = contextvars.Context()
    if gate is None and workspace_uuid is None:
        return task_loop.create_task(coro, name=name, context=context)

    async def run() -> T:
        with bounded_executor.blocking_work_scope(workspace_uuid):
            if gate is not None:
                try:
                    await gate
                except BaseException:
                    coro.close()
                    raise
            return await coro

    def close_cancelled_body(task: asyncio.Task[T]) -> None:
        # Cancellation before the first loop turn never enters run().
        if task.cancelled():
            coro.close()

    task = task_loop.create_task(run(), name=name, context=context)
    task.add_done_callback(close_cancelled_body, context=context)
    return task


async def run_in_workspace_uow(
    ap: typing.Any,
    workspace_uuid: str,
    operation: typing.Callable[[], typing.Awaitable[T]],
) -> T:
    """Run one short persistence section in a detached Cloud task scope.

    This helper deliberately scopes only the supplied operation.  Callers
    should not wrap long-running network or runtime work in a database
    transaction.
    """

    persistence_mgr = getattr(ap, 'persistence_mgr', None)
    if persistence_mgr is None:
        return await operation()
    cloud_runtime = getattr(getattr(persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
    if not cloud_runtime:
        return await operation()

    tenant_uow = getattr(persistence_mgr, 'tenant_uow', None)
    if not callable(tenant_uow):
        raise RuntimeError('Detached Cloud tasks require an explicit tenant unit of work')
    async with tenant_uow(workspace_uuid):
        return await operation()
