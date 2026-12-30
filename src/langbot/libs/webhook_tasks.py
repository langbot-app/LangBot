"""Bound message processing that continues after a platform webhook ACK."""

from __future__ import annotations

import asyncio

from langbot.pkg.core.task_boundary import create_detached_task


class WebhookTasks:
    def __init__(self, limit: int = 100):
        self.pending: set[asyncio.Task] = set()
        self.limit = limit

    def submit(self, handler, event, logger) -> bool:
        if len(self.pending) >= self.limit:
            return False

        async def process():
            try:
                await handler(event)
            except Exception as exc:
                await logger.error(f'Webhook message processing failed: {type(exc).__name__}')

        context = getattr(logger, 'execution_context', None)
        task = create_detached_task(process(), workspace_uuid=getattr(context, 'workspace_uuid', None))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        return True

    async def close(self):
        tasks = list(self.pending)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
