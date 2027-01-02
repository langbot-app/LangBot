"""Runner invocation over plugin and direct runtime transports."""

from __future__ import annotations

import asyncio
import time
import traceback
import typing

from langbot_plugin.entities.io.errors import ActionCallTimeoutError

from ...core import app
from .context_builder import RunnerContextPayload
from .descriptor import RunnerDescriptor
from .errors import RunnerExecutionError


class RunnerInvoker:
    """Invoke a Runner through the transport selected by its descriptor.

    This keeps runtime transport, deadline enforcement, and transport error
    mapping out of the orchestration state machine.
    """

    ap: app.Application

    def __init__(self, ap: app.Application):
        self.ap = ap

    async def invoke(
        self,
        descriptor: RunnerDescriptor,
        context: RunnerContextPayload,
    ) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        """Invoke the runner and yield raw result dictionaries."""
        external = getattr(descriptor, 'source', None) == 'runtime'
        if not external and not self.ap.plugin_connector.is_enable_plugin:
            raise RunnerExecutionError(
                descriptor.id,
                'Plugin system is disabled',
                retryable=False,
            )

        try:
            if external:
                from .runtime_invocation import invoke_runtime

                gen = invoke_runtime(self.ap, descriptor, context)
            else:
                gen = self.ap.plugin_connector.run_runner(
                    plugin_author=descriptor.plugin_author,
                    plugin_name=descriptor.plugin_name,
                    runner_name=descriptor.runner_name,
                    context=context,
                )

            next_result = None
            try:
                while True:
                    if next_result is None:
                        next_result = asyncio.create_task(self._next_with_deadline(gen, descriptor, context))
                    try:
                        result_dict = await next_result
                    except StopAsyncIteration:
                        break
                    next_result = None
                    runtime = context.get('runtime') or {}
                    renewed = result_dict.pop('renewed_deadline_at', None) if isinstance(result_dict, dict) else None
                    if isinstance(renewed, (int, float)) and 'offered_idle_timeout' in runtime:
                        bounded = min(
                            renewed, runtime['hard_deadline_at'], time.time() + runtime['offered_idle_timeout']
                        )
                        runtime['deadline_at'] = max(runtime['deadline_at'] or bounded, bounded)
                    if not isinstance(result_dict, dict) or result_dict.get('type') not in (
                        'run.completed',
                        'run.failed',
                        'run.cancelled',
                    ):
                        # One pending frame keeps Host persistence out of the next transport read.
                        next_result = asyncio.create_task(self._next_with_deadline(gen, descriptor, context))
                    yield result_dict
            finally:
                if next_result is not None:
                    if not next_result.done():
                        next_result.cancel()
                    await asyncio.gather(next_result, return_exceptions=True)
                await self._close_generator(gen, descriptor)

        except asyncio.TimeoutError as e:
            raise RunnerExecutionError(
                descriptor.id,
                'Runner timed out',
                retryable=True,
                error_code='runner.timeout',
            ) from e
        except ActionCallTimeoutError as e:
            raise RunnerExecutionError(
                descriptor.id,
                str(e),
                retryable=True,
                error_code='runner.timeout',
            ) from e
        except RunnerExecutionError:
            raise
        except Exception as e:
            self.ap.logger.error(f'Runner {descriptor.id} unexpected error: {traceback.format_exc()}')
            raise RunnerExecutionError(
                descriptor.id,
                str(e),
                retryable=False,
            )

    async def _next_with_deadline(
        self,
        gen: typing.AsyncGenerator[dict[str, typing.Any], None],
        descriptor: RunnerDescriptor,
        context: RunnerContextPayload,
    ) -> dict[str, typing.Any]:
        """Read the next runner result while enforcing the run deadline."""
        remaining = self._remaining_deadline_seconds(context)
        if remaining is not None and remaining <= 0:
            await self._close_generator(gen, descriptor)
            raise asyncio.TimeoutError

        next_result = asyncio.create_task(anext(gen))
        try:
            while True:
                if remaining is None:
                    return await next_result
                try:
                    return await asyncio.wait_for(asyncio.shield(next_result), timeout=remaining)
                except asyncio.TimeoutError:
                    # The Host can extend the deadline while a blocking interaction
                    # is active. Keep the same pending read when that happens.
                    renewed = self._remaining_deadline_seconds(context)
                    if renewed is None or renewed <= 0:
                        raise
                    remaining = renewed
        except StopAsyncIteration:
            if self._is_deadline_exhausted(context):
                raise asyncio.TimeoutError
            raise
        except asyncio.TimeoutError:
            next_result.cancel()
            await asyncio.gather(next_result, return_exceptions=True)
            await self._close_generator(gen, descriptor)
            raise
        finally:
            if not next_result.done():
                next_result.cancel()
                await asyncio.gather(next_result, return_exceptions=True)

    def _remaining_deadline_seconds(
        self,
        context: RunnerContextPayload,
    ) -> float | None:
        runtime = context.get('runtime') or {}
        deadline_at = runtime.get('deadline_at')
        if deadline_at is None:
            return None
        try:
            return float(deadline_at) - time.time()
        except (TypeError, ValueError):
            return None

    def _is_deadline_exhausted(self, context: RunnerContextPayload) -> bool:
        remaining = self._remaining_deadline_seconds(context)
        return remaining is not None and remaining <= 0

    async def _close_generator(
        self,
        gen: typing.AsyncGenerator[dict[str, typing.Any], None],
        descriptor: RunnerDescriptor,
    ) -> None:
        try:
            await gen.aclose()
        except Exception as e:
            self.ap.logger.warning(f'Failed to close runner {descriptor.id}: {e}')
