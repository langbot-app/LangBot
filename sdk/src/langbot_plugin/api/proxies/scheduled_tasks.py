"""Typed convenience proxy for plugin-owned scheduled tasks."""

from __future__ import annotations

from typing import Any


class ScheduledTasksProxy:
    def __init__(self, workspace):
        self._workspace = workspace

    async def upsert(self, key: str, **schedule_data: Any):
        return await self._workspace.call(
            "schedule.self.upsert", key=key, schedule_data=schedule_data
        )

    async def schedule_once(self, key: str, **schedule_data: Any):
        schedule_data = dict(schedule_data)
        schedule_data["schedule_type"] = "once"
        return await self._workspace.call(
            "schedule.self.schedule_once", key=key, schedule_data=schedule_data
        )

    async def list(self, **filters: Any):
        return await self._workspace.call("schedule.self.list", **filters)

    async def get(self, key: str):
        return await self._workspace.call("schedule.self.get", key=key)

    async def pause(self, key: str):
        return await self._workspace.call("schedule.self.pause", key=key)

    async def resume(self, key: str, **kwargs: Any):
        return await self._workspace.call("schedule.self.resume", key=key, **kwargs)

    async def delete(self, key: str):
        return await self._workspace.call("schedule.self.delete", key=key)

    async def trigger(self, key: str):
        return await self._workspace.call("schedule.self.trigger", key=key)

    async def preview(self, **schedule_data: Any):
        return await self._workspace.call(
            "schedule.self.preview", schedule_data=schedule_data
        )
