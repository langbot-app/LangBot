"""Stateful E2B control plane shared by SDK tests. Keep the provider across restarts."""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qsl

from aiohttp import web
from aiohttp.test_utils import TestServer


@dataclass
class Sandbox:
    sandbox_id: str
    metadata: dict[str, str]
    state: str = "running"
    timeout_sec: int | None = None
    created_at: float = field(default_factory=time.time)
    billed_active_windows: list[tuple[float, float | None]] = field(
        default_factory=list
    )

    def __post_init__(self):
        if self.state in ("running", "pausing"):
            self.billed_active_windows.append((self.created_at, None))

    def transition(self, state, now):
        if self.state == state:
            return
        if state in ("paused", "stopped") and self.billed_active_windows:
            start, end = self.billed_active_windows[-1]
            if end is None:
                self.billed_active_windows[-1] = (start, now)
        elif state == "running" and self.state != "pausing":
            self.billed_active_windows.append((now, None))
        self.state = state

    def summary(self):
        return {
            "sandboxID": self.sandbox_id,
            "metadata": self.metadata.copy(),
            "state": self.state,
        }


def page(rows, query, page_size):
    start = int(query.get("nextToken", 0))
    end = start + min(page_size, int(query.get("limit", page_size)))
    headers = {"x-next-token": str(end)} if end < len(rows) else {}
    return rows[start:end], headers


class SandboxStore:
    """Shared by the HTTP provider and tests that replace SDK methods directly."""

    def __init__(self, *, clock=None):
        self.clock = clock or time.time
        self.rows: dict[str, Sandbox] = {}

    def add(self, sandbox_id, metadata, state="running", timeout_sec=None):
        row = Sandbox(sandbox_id, metadata, state, timeout_sec, self.clock())
        self.rows[sandbox_id] = row
        return row

    def disappear(self, sandbox_id):
        self.rows[sandbox_id].transition("stopped", self.clock())


class FakeE2B(SandboxStore):
    """Faults persist until cleared, including across SDK retries.

    errors fail before the operation. lost_ack and reply_delay apply after mutation.
    Queue listing snapshots (including []) to simulate stale or missing rows.
    Register guest routes on app before entering serve().
    """

    def __init__(self, *, clock=None, api_key="fixture-key", page_size=100):
        super().__init__(clock=clock)
        self.api_key = api_key
        self.page_size = page_size
        self.calls = []
        self.bodies = []
        self.queries = []
        self.latency = {}
        self.errors = {}
        self.lost_ack = {}
        self.reply_delay = {}
        self.listings = deque()
        self.reject_extended_filter = False
        self.pause_state = "paused"
        self.next_id = None
        self.app = web.Application()
        for prefix in ("", "/v2"):
            path = prefix + "/sandboxes"
            self.app.router.add_post(path, self.handle)
            self.app.router.add_get(path, self.handle)
            item = path + "/{sandbox_id}"
            self.app.router.add_get(item, self.handle)
            self.app.router.add_delete(item, self.handle)
            self.app.router.add_post(
                item + "/{action:pause|connect|timeout}", self.handle
            )

    @asynccontextmanager
    async def serve(self):
        async with TestServer(self.app, host="127.0.0.1") as server:
            url = str(server.make_url("/")).rstrip("/")
            yield dict(api_url=url, sandbox_url=url, api_key=self.api_key)

    def listing(self, query):
        if self.listings:
            return self.listings.popleft()
        tags = dict(parse_qsl(query.get("metadata", "")))
        states = query.get("state", "running,paused,pausing").split(",")
        return [
            self.detail(row)
            for row in self.rows.values()
            if row.state in states and tags.items() <= row.metadata.items()
        ]

    def detail(self, row):
        start = dt.datetime.fromtimestamp(row.created_at, dt.timezone.utc)
        end = start + dt.timedelta(seconds=row.timeout_sec or 3600)
        return dict(
            row.summary(),
            templateID="base",
            clientID="fixture",
            envdVersion="0.5.0",
            startedAt=start.isoformat(),
            endAt=end.isoformat(),
            cpuCount=2,
            memoryMB=4096,
            diskSizeMB=1024,
            pausedRetentionSeconds=None,
            expiresAt=None,
        )

    def error(self, status):
        return web.json_response(
            {"code": status, "message": self.api_key}, status=status
        )

    async def handle(self, request):
        if request.headers.get("X-API-Key") != self.api_key:
            return self.error(401)
        sid = request.match_info.get("sandbox_id")
        op = (
            request.match_info.get("action")
            or {
                "POST": "create",
                "DELETE": "kill",
                "GET": "info" if sid else "list",
            }[request.method]
        )
        body = await request.json() if request.can_read_body else {}
        self.calls.append((request.method, request.path.removeprefix("/v2")))
        self.bodies.append(body)
        self.queries.append(dict(request.query))
        if op in self.latency:
            await asyncio.sleep(self.latency[op])
        if op in self.errors:
            return self.error(self.errors[op])
        response = self.apply(op, sid, body, request.query)
        if op in self.reply_delay:
            await asyncio.sleep(self.reply_delay[op])
        if op in self.lost_ack:
            return self.error(self.lost_ack[op])
        return response

    def apply(self, op, sid, body, query):
        if op == "list":
            if self.reject_extended_filter and "pausing" in query.get("state", ""):
                return self.error(400)
            items, headers = page(self.listing(query), query, self.page_size)
            return web.json_response(items, headers=headers)
        if op == "create":
            sid = self.next_id or f"sbx-{len(self.rows) + 1}"
            self.next_id = None
            row = self.add(
                sid, body.get("metadata") or {}, timeout_sec=body.get("timeout")
            )
            return web.json_response(self.detail(row), status=201)
        row = self.rows.get(sid)
        if row is None or row.state == "stopped":
            return self.error(404)
        if op == "kill":
            self.disappear(sid)
        elif op == "pause":
            row.transition(self.pause_state, self.clock())
        elif op in ("connect", "timeout"):
            row.timeout_sec = body.get("timeout", row.timeout_sec)
            if op == "connect":
                row.transition("running", self.clock())
                return web.json_response(self.detail(row), status=201)
        elif op == "info":
            return web.json_response(self.detail(row))
        return web.Response(status=204)
