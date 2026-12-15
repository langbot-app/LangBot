"""Opt-in performance recording, including compatibility with released SDKs."""

from __future__ import annotations

import asyncio
import contextlib
import functools

try:
    from langbot_plugin.utils.perf import enabled, record, span, start
except ImportError:  # The separately published SDK may predate local spans.

    def enabled():
        return False

    def start():
        return 0

    def record(*args, **kwargs):
        pass

    def span(*args, **kwargs):
        return contextlib.nullcontext()


try:
    from langbot_plugin.utils.perf import record_process
except ImportError:  # Request tracing predates process intervals.
    record_process = None


def sample_ready_delay():
    """Measure one event loop turn without delaying the caller or starting a polling task."""
    began = start()
    if began:
        asyncio.get_running_loop().call_soon(record, 'loop.ready_sample', began)


def timed(name):
    """Measure a coroutine without wrapping its disabled path."""

    def decorate(fn):
        if not enabled():
            return fn

        @functools.wraps(fn)
        async def measured(*args, **kwargs):
            with span(name):
                return await fn(*args, **kwargs)

        return measured

    return decorate


__all__ = ['enabled', 'record', 'record_process', 'sample_ready_delay', 'span', 'start', 'timed']
