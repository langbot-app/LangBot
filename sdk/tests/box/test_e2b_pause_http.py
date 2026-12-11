"""Exercise the installed E2B SDK's pause and status HTTP contract on loopback."""

import datetime as dt
import logging

from aiohttp import web
from aiohttp.test_utils import TestServer as HTTPTestServer
import pytest

from langbot_plugin.box.e2b_backend import E2BSandboxBackend
from langbot_plugin.box.errors import BoxError
from langbot_plugin.box.models import (
    BoxNetworkMode,
    BoxSessionInfo,
    E2BConnectionConfig,
)


@pytest.mark.parametrize(
    ("pause_status", "reported_id", "state", "confirmed"),
    [
        pytest.param(204, "retained", "paused", True, id="204-paused"),
        pytest.param(409, "retained", "paused", True, id="409-paused"),
        pytest.param(409, "retained", "running", False, id="409-running"),
        pytest.param(409, "different", "paused", False, id="409-wrong-sandbox"),
    ],
)
async def test_durable_pause_uses_provider_state(
    pause_status, reported_id, state, confirmed
):
    sandbox_path = "/sandboxes/retained"
    calls = []

    async def pause(request):
        calls.append((request.method, request.path))
        if pause_status == 204:
            return web.Response(status=204)
        return web.json_response({"code": 409, "message": "pause conflict"}, status=409)

    async def get_info(request):
        calls.append((request.method, request.path))
        # The SDK deserializes a SandboxDetail before it exposes SandboxInfo.state.
        return web.json_response(
            {
                "sandboxID": reported_id,
                "state": state,
                "pausedRetentionSeconds": None,
                "expiresAt": None,
                "templateID": "base",
                "clientID": "fixture",
                "startedAt": "2025-01-01T00:00:00Z",
                "endAt": "2025-01-01T01:00:00Z",
                "envdVersion": "0.5.0",
                "cpuCount": 1,
                "memoryMB": 128,
                "diskSizeMB": 128,
            }
        )

    app = web.Application()
    app.router.add_post(sandbox_path + "/pause", pause)
    app.router.add_get(sandbox_path, get_info)
    async with HTTPTestServer(app, host="127.0.0.1") as server:
        endpoint = str(server.make_url("/"))
        backend = E2BSandboxBackend(
            logging.getLogger(__name__),
            connection_config=E2BConnectionConfig(
                api_url=endpoint, sandbox_url=endpoint, api_key="local-test-key"
            ),
        )
        now = dt.datetime.now(dt.timezone.utc)
        session = BoxSessionInfo(
            session_id="runtime-session",
            backend_name="e2b",
            backend_session_id="retained",
            network=BoxNetworkMode.OFF,
            image="base",
            durable_workspace="assistant",
            created_at=now,
            last_used_at=now,
        )
        session._durable_owner = "owner"
        if confirmed:
            await backend.stop_session(session)
        else:
            with pytest.raises(BoxError, match="not confirmed paused"):
                await backend.stop_session(session)

    assert calls[0] == ("POST", sandbox_path + "/pause")
    # E2B 2.21 returns the sandbox ID for both 204 and 409, so even a 204
    # requires verification. Later SDKs return an unambiguous True on success.
    if pause_status == 409 or len(calls) > 1:
        assert calls[1:] == [("GET", sandbox_path)]
