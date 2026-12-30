"""Stateful refinement checks for the four Box lifecycle models."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
import pytest

from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxCapacityExceededError,
    BoxError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
)
from langbot_plugin.box.models import BoxExecutionStatus
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.start_recovery import StartProbeResult as Probe
from langbot_plugin.box.tenancy import namespace_session_id

from .lifecycle_model import (
    LOG,
    check_directories,
    check_slots,
    close_runtime,
    inline_io,
    late_upload,
    managed_runtime,
    wait_for_pause,
)
from .test_admission import _context, _grant
from .test_network_workspace import _CONTEXT, _spec
from .test_runtime import FakeBackend

NAMES = ("red", "green", "blue")
names = st.sampled_from(NAMES)


class BoxMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.tmp = TemporaryDirectory()
        self.loop = asyncio.new_event_loop()
        self.io = inline_io(self.loop)
        self.io.start()
        self.run = self.loop.run_until_complete
        self.backend = FakeBackend(LOG, "docker")
        self.rt = BoxRuntime(
            LOG,
            backends=[self.backend],
            max_sessions=2,
            data_dir=Path(self.tmp.name) / "local",
        )
        self.rt.start_background_reaper = lambda: None
        self.run(self.rt.initialize())
        self.cloud, self.provider, self.ctx, self.spec = self.run(
            managed_runtime(Path(self.tmp.name) / "managed")
        )
        self.live = {}
        self.failed = set()
        self.retired = {}
        self.holds = set()

    @rule(name=names)
    def create_session(self, name):
        spec = _spec(name)
        create = self.rt.create_session(spec, _CONTEXT)
        if name in self.failed:
            with pytest.raises(BoxError, match="fenced"):
                self.run(create)
        elif name not in self.live and len(self.live) + len(self.failed) == 2:
            with pytest.raises(BoxCapacityExceededError):
                self.run(create)
        else:
            gen = self.run(create)["session_generation"]
            if name not in self.live and name in self.retired:
                self.retired[name] = self.retired[name][0], False
            assert self.live.setdefault(name, gen) == gen
            assert self.rt._sessions[spec.session_id].lease_count == 0

    def bound(self, name):
        return _spec(name, expected_session_generation=self.live[name])

    @precondition(lambda self: bool(self.live))
    @rule(data=st.data())
    def execute_ok(self, data):
        name = data.draw(st.sampled_from(sorted(self.live)))
        result = self.run(self.rt.execute(self.bound(name), _CONTEXT))
        assert result.status == BoxExecutionStatus.COMPLETED
        assert (
            self.backend.exec_calls[-1][0]
            == self.rt._sessions[result.session_id].info.backend_session_id
        )

    @precondition(lambda self: bool(self.live))
    @rule()
    def execute_timeout(self):
        name = next(iter(self.live))
        with patch.object(self.backend, "exec_status", BoxExecutionStatus.TIMED_OUT):
            result = self.run(self.rt.execute(self.bound(name), _CONTEXT))
        assert result.status == BoxExecutionStatus.TIMED_OUT
        self.retired[name] = self.live.pop(name), True

    @precondition(lambda self: bool(self.live))
    @rule()
    def execute_cancel(self):
        name = next(iter(self.live))

        async def cancel():
            entered = asyncio.Event()

            async def block(*args):
                entered.set()
                await asyncio.Future()

            with patch.object(self.backend, "exec", block):
                task = asyncio.create_task(self.rt.execute(self.bound(name), _CONTEXT))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

        self.run(cancel())
        self.retired[name] = self.live.pop(name), False

    @precondition(lambda self: bool(self.live))
    @rule()
    def upload_with_concurrent_delete(self):
        name = next(iter(self.live))
        self.retired[name] = self.live[name], False
        self.live[name] = self.run(late_upload(self.rt, _spec(name), _CONTEXT))

    @precondition(lambda self: bool(self.live))
    @rule()
    def delete_session(self):
        name = next(iter(self.live))
        self.run(self.rt.delete_session(_spec(name).session_id))
        self.retired[name] = self.live.pop(name), False

    @precondition(lambda self: bool(self.retired))
    @rule(recover=st.booleans())
    def recreate_same_id(self, recover):
        name = next(iter(self.retired))
        old, timed_out = self.retired[name]
        if name in self.failed:
            return
        before = len(self.backend.exec_calls)
        with pytest.raises(BoxSessionNotFoundError) as caught:
            self.run(
                self.rt.execute(_spec(name, expected_session_generation=old), _CONTEXT)
            )
        assert isinstance(caught.value, BoxSessionRetiredByTimeoutError) == timed_out
        assert len(self.backend.exec_calls) == before
        if recover:
            spec = _spec(name, recover_from_generation=old)
            if not timed_out:
                with pytest.raises(BoxSessionNotFoundError):
                    self.run(self.rt.create_session(spec, _CONTEXT))
                return
            if len(self.live) + len(self.failed) < 2 or name in self.live:
                gen = self.run(self.rt.create_session(spec, _CONTEXT))[
                    "session_generation"
                ]
                assert gen != old and self.live.setdefault(name, gen) == gen
        else:
            self.create_session(name)
        if name in self.live:
            assert self.live[name] != old

    @precondition(lambda self: len(self.live) + len(self.failed) < 2)
    @rule(data=st.data())
    def uncertain_start_fail(self, data):
        name = data.draw(
            st.sampled_from(sorted(set(NAMES) - self.live.keys() - self.failed))
        )
        with patch.object(
            self.backend, "start_session", side_effect=RuntimeError("uncertain")
        ):
            with pytest.raises(RuntimeError, match="uncertain"):
                self.run(self.rt.create_session(_spec(name), _CONTEXT))
        self.failed.add(name)
        self.create_session(name)

    @precondition(lambda self: bool(self.failed))
    @rule(probe=st.sampled_from([Probe.UNKNOWN, Probe.STOPPED, Probe.LIVE]))
    def reconcile_reaper(self, probe):
        self.backend.probe_result = probe
        for attempt in self.rt._failed_start_workspaces.values():
            attempt.next_probe_at = 0
        self.run(self.rt._reconcile_failed_starts())
        if probe == Probe.STOPPED:
            self.failed.clear()
        else:
            assert all(
                a.last_probe_result == probe
                for a in self.rt._failed_start_workspaces.values()
            )

    @rule(token=st.sampled_from(["a" * 32, "b" * 32]))
    def acquire_turn(self, token):
        row = self.run(
            self.cloud.create_session(
                self.spec.model_copy(update={"managed_turn_id": token}), self.ctx
            )
        )
        assert row["managed_turn_tracked"]
        self.holds.add(token)

    @precondition(lambda self: bool(self.holds))
    @rule(lost=st.booleans())
    def finish_turn(self, lost):
        token = min(self.holds)
        sid = self.spec.session_id
        session = self.cloud._sessions[sid]
        self.provider.lose_pause = lost
        assert self.run(
            self.cloud.finish_managed_turn(
                sid, session.info.session_generation, token, self.ctx
            )
        )
        self.holds.remove(token)
        if not self.holds:
            self.run(wait_for_pause(self.cloud, sid))
            assert session.managed_turns == set()
            assert self.provider.rows == {session.info.backend_session_id: "paused"}
            assert session.pause_state == ("pause_unknown" if lost else "paused")
            assert self.cloud._occupied_session_slots() == int(lost)
            self.acquire_turn(token)
            bound = self.spec.model_copy(
                update={"expected_session_generation": session.info.session_generation}
            )
            self.run(self.cloud.execute(bound, self.ctx))
            assert session.pause_state == "active"
            assert self.provider.rows == {session.info.backend_session_id: "running"}

    @precondition(lambda self: bool(self.holds))
    @rule()
    def unconfirmed_delete(self):
        with patch.object(self.provider, "reject_kill", True):
            with pytest.raises(BoxError, match="Unconfirmed kill"):
                self.run(self.cloud.delete_session(self.spec.session_id))
            assert self.provider.rows and self.cloud._occupied_session_slots() == 1
        self.run(self.cloud.delete_session(self.spec.session_id))
        self.holds.clear()
        assert not self.provider.rows

    @rule()
    def advance_placement(self):
        old = self.ctx
        self.ctx = _context(generation=old.placement_generation + 1)
        self.run(self.cloud.upsert_sandbox_admission_grant(_grant(self.ctx)))
        with pytest.raises(BoxAdmissionError):
            self.run(self.cloud.execute(self.spec, old))
        self.holds.clear()
        assert not self.provider.rows
        self.spec = self.spec.model_copy(
            update={"session_id": namespace_session_id(self.ctx, "global")}
        )

    @invariant()
    def model_matches_runtime(self):
        check_slots(self.rt, _CONTEXT)
        check_slots(self.cloud, self.ctx)
        check_directories(self.rt)
        assert not self.rt._session_leases and not self.rt._active_exec_counts
        assert self.rt._occupied_session_slots() == len(self.live) + len(self.failed)
        owner = _CONTEXT.instance_uuid, _CONTEXT.workspace_uuid
        for name, (generation, timed_out) in self.retired.items():
            proof = self.rt._timeout_retirements.match(
                owner, _CONTEXT.placement_generation, _spec(name).session_id, generation
            )
            assert (proof is not None) == timed_out
            if proof is not None:
                assert proof.successor_generation == self.live.get(name)
        assert set(self.rt._failed_start_workspaces) == {
            _spec(n).session_id for n in self.failed
        }
        assert {
            sid: s.info.session_generation for sid, s in self.rt._sessions.items()
        } == {_spec(n).session_id: gen for n, gen in self.live.items()}
        assert (
            len(self.provider.rows)
            == len(self.cloud._sessions)
            == int(bool(self.holds))
        )
        if self.holds:
            assert (
                self.cloud._sessions[self.spec.session_id].managed_turns == self.holds
            )

    def teardown(self):
        try:
            self.reconcile_reaper(Probe.STOPPED)
            self.run(close_runtime(self.rt))
            self.run(close_runtime(self.cloud))
            assert not self.provider.rows and not asyncio.all_tasks(self.loop)
        finally:
            self.io.stop()
            self.loop.close()
            self.tmp.cleanup()


TestBoxRuntime = BoxMachine.TestCase
TestBoxRuntime.settings = settings(
    max_examples=int(os.getenv("LANGBOT_HYPOTHESIS_EXAMPLES", "30")),
    stateful_step_count=25,
    deadline=None,
)
