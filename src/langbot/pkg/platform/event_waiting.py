"""Let a run that waits for a person give the event stream back.

Many adapters hand over one event at a time, so the answer a run waits for would
never arrive while the event that started it is still being handled.
"""

import asyncio
import contextvars

_released: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar('ingress_released', default=None)


def release() -> None:
    """The event being handled goes on in the background."""
    event = _released.get()
    if event is not None:
        event.set()


async def handle(run, background: set[asyncio.Task]):
    """Wait for ``run`` to finish, or to wait for a person."""
    released = asyncio.Event()
    token = _released.set(released)
    try:
        task = asyncio.create_task(run())
    finally:
        _released.reset(token)
    signal = asyncio.create_task(released.wait())
    try:
        await asyncio.wait((task, signal), return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        signal.cancel()
    if task.done():
        return task.result()
    background.add(task)

    def finished(done):
        background.discard(done)
        if not done.cancelled():
            # Failures of an event are recorded where it is handled.
            done.exception()

    task.add_done_callback(finished)
    return None
