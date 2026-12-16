"""Metered provider admission, durable usage windows and host-only acknowledgements."""

from __future__ import annotations

import datetime as dt
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.errors import (
    BoxAdmissionError,
)
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.server import BoxServerHandler
from langbot_plugin.entities.io.context import ActionContext


_LOG = logging.getLogger(__name__)
_CONTEXT = ActionContext(
    instance_uuid="host-a", workspace_uuid="ws-1", placement_generation=1
)


@pytest.mark.parametrize(
    "action",
    [
        LangBotToBoxAction.FINALIZE_USAGE,
        LangBotToBoxAction.PEEK_USAGE_RECORDS,
        LangBotToBoxAction.ACK_USAGE_RECORDS,
    ],
)
async def test_usage_controls_require_authenticated_host(action):
    handler = BoxServerHandler(
        MagicMock(),
        BoxRuntime(_LOG),
        host_control_authenticated=False,
        trusted_instance_uuid="host-a",
    )
    with pytest.raises(PermissionError):
        handler.validate_inbound_action_context(action.value, None)


@pytest.mark.parametrize("backend", ["docker", "nsjail", "e2b", "opensandbox", "host"])
async def test_unmetered_providers_reject_platform_usage_before_start(
    tmp_path, backend
):
    from langbot_plugin.box.backend import BaseSandboxBackend

    provider = MagicMock(spec=BaseSandboxBackend)
    provider.name = backend
    runtime = BoxRuntime(_LOG, data_dir=tmp_path, backends=[provider])
    spec = BoxSpec(
        session_id="nonbillable",
        backend=backend,
        credential_source="platform",
        sandbox_config_revision=1,
    )
    with pytest.raises(BoxAdmissionError, match="metered connection"):
        await runtime.create_session(spec, _CONTEXT)
    provider.start_session.assert_not_called()
    assert runtime.peek_usage_records() == []


async def test_non_metered_provider_does_not_advertise_billing(tmp_path, monkeypatch):
    from langbot_plugin.box.nsjail_backend import NsjailBackend

    jail = NsjailBackend(_LOG)
    runtime = BoxRuntime(_LOG, data_dir=tmp_path, backends=[jail])
    runtime.init(
        {
            "backend": "nsjail",
            "admission": {"required": True, "required_backend": "nsjail"},
        }
    )
    runtime._backend = jail
    monkeypatch.setattr(
        runtime,
        "get_readiness",
        AsyncMock(return_value={"ready": True, "backend": {"name": "nsjail"}}),
    )
    assert "sandbox_billing_version" not in await runtime.get_backend_info()


async def test_meter_uses_only_confirmed_time_and_preserves_window_identity(tmp_path):
    from langbot_plugin.box.backend import MeteredSandboxBackend
    from langbot_plugin.box.models import BoxSessionInfo
    from langbot_plugin.box.usage import SandboxUsageOutbox, SessionMeter

    provider = MagicMock(spec=MeteredSandboxBackend)
    provider.billing_template.return_value = "provider-image"
    provider.confirm_platform_allocation.side_effect = [True, True, False, True, True]
    spec = BoxSpec(
        session_id="test", credential_source="platform", sandbox_config_revision=7
    )
    stamp = dt.datetime.now(dt.timezone.utc)
    info = BoxSessionInfo(
        session_id="test",
        session_generation="generation",
        backend_name="test-provider",
        backend_session_id="allocation",
        credential_source="platform",
        image="base",
        network=spec.network,
        created_at=stamp,
        last_used_at=stamp,
    )
    outbox = SandboxUsageOutbox(tmp_path, "instance")
    meter = SessionMeter(provider, spec, info, "workspace", outbox, 10.0)
    assert meter.matches(spec.model_copy(update={"sandbox_config_revision": 99}))
    assert not meter.matches(
        spec.model_copy(update={"platform_connection_id": "a" * 64})
    )
    async with meter.lock:
        assert await meter.confirm(69.9)
        await meter.emit()
        assert not outbox.peek(10, 0)
        assert await meter.confirm(70.25)
        await meter.emit()
        assert not await meter.confirm(90)
        await meter.emit(final=True)
        await meter.emit(final=True)
        assert await meter.resume(150)
        assert await meter.confirm(153.4)
        await meter.emit(final=True)
    rows = outbox.peek(10, 0)
    assert [(r["event_id"], r["duration_seconds"]) for r in rows] == [
        ("sbx:generation:0", 60),
        ("sbx:generation:1", 1),
        ("sbx:generation:2", 4),
    ]
    assert all(
        r["template"] == "provider-image" and r["sandbox_config_revision"] == 7
        for r in rows
    )
    assert rows[0]["ended_at"] == rows[1]["started_at"]
    assert rows[1]["ended_at"] < rows[2]["started_at"]


async def test_opensandbox_accumulates_active_intervals_only_after_commit(
    tmp_path, monkeypatch
):
    from langbot_plugin.box.backend import MeteredSandboxBackend
    from langbot_plugin.box.models import BoxSessionInfo
    from langbot_plugin.box.usage import SandboxUsageOutbox, SessionMeter

    provider = MagicMock(spec=MeteredSandboxBackend)
    provider.billing_version = 2
    provider.billing_template.return_value = "provider-image"
    provider.confirm_platform_allocation.return_value = True
    spec = BoxSpec(
        session_id="global",
        backend="opensandbox",
        credential_source="platform",
        sandbox_config_revision=7,
        platform_connection_id="a" * 64,
    )
    start = 1_800_000_000.0
    stamp = dt.datetime.fromtimestamp(start, tz=dt.timezone.utc)
    generation = "d" * 32
    info = BoxSessionInfo(
        session_id=spec.session_id,
        session_generation=generation,
        backend_name="opensandbox",
        backend_session_id="allocation",
        credential_source="platform",
        image="base",
        network=spec.network,
        created_at=stamp,
        last_used_at=stamp,
    )
    outbox = SandboxUsageOutbox(tmp_path, "instance")
    meter = SessionMeter(provider, spec, info, "workspace", outbox, start)
    async with meter.lock:
        assert await meter.confirm(start + 1.2344)
        with monkeypatch.context() as patch:
            failed = MagicMock(side_effect=OSError("disk full"))
            patch.setattr(outbox, "append", failed)
            with pytest.raises(OSError):
                await meter.emit(final=True)
        assert not outbox.peek(10, 0)
        await meter.emit(final=True)
        assert outbox.peek(10, 0) == [failed.call_args.args[0].model_dump()]
        # 1.2344 s + 8.7656 s is exactly 10 s despite two independent roundings.
        assert await meter.resume(start + 100)
        assert await meter.confirm(start + 108.7656)
        await meter.emit(final=True)
        assert await meter.resume(start + 200)
        assert await meter.confirm(start + 260.375)
        await meter.emit()
        await meter.emit(final=True)
        await meter.emit(final=True)

    rows = SandboxUsageOutbox(tmp_path, "instance").peek(10, 0)
    assert [r["duration_seconds"] for r in rows] == [2, 9, 60, 1]
    assert [r["cumulative_active_ms"] for r in rows] == [1235, 10000, 70000, 70375]
    for index, row in enumerate(rows):
        assert row["backend"] == "opensandbox"
        assert row["session_generation"] == generation
        assert row["event_id"] == f"sbx:{generation}:{index}"
        assert row["window_index"] == index
