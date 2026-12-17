"""Exercise the real SDK on loopback, including Cube's partial control replies."""

import logging

from aiohttp import web
import pytest

from tests.helpers.fake_e2b import FakeE2B

from langbot_plugin.box import e2b_backend
from langbot_plugin.box.errors import BoxError
from langbot_plugin.box.models import BoxSpec, E2BConnectionConfig


@pytest.fixture
async def provider(monkeypatch):
    for name in ("_e2b_available", "_AsyncSandbox", "_CommandResult"):
        monkeypatch.setattr(e2b_backend, name, None)
    monkeypatch.delenv("E2B_DEBUG", raising=False)

    class PartialProvider(FakeE2B):
        state = "paused"
        listed_id = connected_id = "original"
        owner = "receipt"
        pause_status = 204

        def listing(self, query):
            assert query["metadata"] == "langbot-managed-owner=receipt"
            return [
                {
                    "sandboxID": self.listed_id,
                    "metadata": {"langbot-managed-owner": self.owner},
                    "state": self.state,
                }
            ]

        def apply(self, op, sid, body, query):
            if op == "pause" and self.pause_status != 204:
                # Some compatible providers omit the required "code" field.
                return web.json_response(
                    {"message": self.api_key}, status=self.pause_status
                )
            if op in ("create", "connect"):
                assert body["timeout"] == 87
                if op == "create":
                    assert body["metadata"] == {"langbot-managed-owner": "receipt"}
                elif self.connected_id is None:
                    return self.error(404)
            return super().apply(op, sid, body, query)

        def detail(self, row):
            return dict(
                sandboxID=self.connected_id,
                templateID="base",
                clientID="fixture",
                envdVersion="0.5.0",
            )

    control = PartialProvider()
    control.next_id = "original"
    async with control.serve() as options:
        backend = e2b_backend.E2BSandboxBackend(
            logging.getLogger(__name__),
            connection_config=E2BConnectionConfig(**options),
        )
        await backend.initialize()
        session = await backend.start_managed_session(
            BoxSpec(session_id="managed", image="base", idle_ttl_sec=87), "receipt"
        )
        yield control, backend, session


async def test_managed_resume_preserves_original_vm_and_idle_timeout(provider):
    control, backend, session = provider
    await backend.pause_managed_session(session)
    assert await backend.is_session_alive(session)
    await backend.resume_managed_session(session)
    assert control.calls.count(("POST", "/sandboxes")) == 1
    assert ("POST", "/sandboxes/original/pause") in control.calls
    assert control.calls[-1] == ("POST", "/sandboxes/original/connect")
    assert not any(path == "/sandboxes/original" for _, path in control.calls)
    assert session.backend_session_id == "original"


@pytest.mark.parametrize(
    ("sandbox_id", "owner", "state", "confirm"),
    [
        ("original", "receipt", "paused", True),
        ("original", "receipt", "pausing", False),
        ("original", "receipt", "running", False),
        ("original", "another", "paused", False),
        ("another", "receipt", "paused", False),
    ],
)
async def test_managed_pause_requires_the_same_owner_id_and_final_state(
    provider, sandbox_id, owner, state, confirm
):
    control, backend, session = provider
    control.pause_status = 409
    control.listed_id, control.owner, control.state = sandbox_id, owner, state
    if confirm:
        await backend.pause_managed_session(session)
    else:
        with pytest.raises(BoxError) as exc:
            await backend.pause_managed_session(session)
        assert "fixture-key" not in str(exc.value)
    assert control.calls[-1] == ("GET", "/sandboxes")


async def test_managed_pause_falls_back_to_standard_e2b_state_filter(provider):
    control, backend, session = provider
    control.pause_status = 409
    control.reject_extended_filter = True
    await backend.pause_managed_session(session)
    assert control.calls.count(("GET", "/sandboxes")) == 2


@pytest.mark.parametrize("connected_id", ["different", None])
async def test_managed_resume_never_replaces_a_missing_or_different_vm(
    provider, connected_id
):
    control, backend, session = provider
    control.connected_id = connected_id
    with pytest.raises(BoxError) as exc:
        await backend.resume_managed_session(session)
    assert "fixture-key" not in str(exc.value)
    assert control.calls == [
        ("POST", "/sandboxes"),
        ("POST", "/sandboxes/original/connect"),
    ]


@pytest.mark.parametrize("state", ["running", "paused", "pausing"])
async def test_platform_connect_not_found_with_listed_vm_is_not_expiry(provider, state):
    from langbot_plugin.box.errors import BoxSessionNotFoundError

    control, backend, session = provider
    session.credential_source = "platform"
    control.connected_id = None
    control.state = state
    with pytest.raises(BoxError) as error:
        await backend.resume_managed_session(session)
    assert not isinstance(error.value, BoxSessionNotFoundError)
    assert control.calls[-1] == ("GET", "/sandboxes")
    assert all(method != "DELETE" for method, _ in control.calls)


@pytest.mark.parametrize(
    "owner, state", [("another", "running"), ("receipt", "unknown")]
)
async def test_uncertain_liveness_does_not_allow_managed_replacement(
    provider, owner, state
):
    control, backend, session = provider
    control.owner, control.state = owner, state
    with pytest.raises(BoxError):
        await backend.is_session_alive(session)
    assert control.calls == [("POST", "/sandboxes"), ("GET", "/sandboxes")]


@pytest.mark.parametrize("operation", ["exec", "upload", "download", "quota"])
async def test_managed_operations_reject_a_different_guest_before_io(
    provider, operation
):
    control, backend, session = provider
    control.connected_id = "another"
    with pytest.raises(BoxError):
        if operation == "exec":
            await backend.exec(
                session, BoxSpec(session_id="managed", cmd="true", timeout_sec=10)
            )
        elif operation == "upload":
            await backend.upload_file(session, "/workspace/file", b"data", 32)
        elif operation == "download":
            await backend.download_file(session, "/workspace/file", 32)
        else:
            await backend.check_workspace_quota(session, 128, 100, "before")
    assert control.calls == [
        ("POST", "/sandboxes"),
        ("POST", "/sandboxes/original/connect"),
    ]
