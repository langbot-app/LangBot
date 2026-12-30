"""Exercise the installed E2B SDK's pause and status HTTP contract on loopback."""

import datetime as dt
import logging

import pytest

from tests.helpers.fake_e2b import FakeE2B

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

    class DurableProvider(FakeE2B):
        def detail(self, row):
            return {**super().detail(row), "sandboxID": reported_id}

    provider = DurableProvider()
    provider.add("retained", {}, state)
    if pause_status != 204:
        provider.errors["pause"] = pause_status
    calls = provider.calls
    async with provider.serve() as options:
        backend = E2BSandboxBackend(
            logging.getLogger(__name__),
            connection_config=E2BConnectionConfig(**options),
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
