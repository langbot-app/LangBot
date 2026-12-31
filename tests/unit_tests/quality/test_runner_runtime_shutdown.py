"""Exercise the process boundary used by the browser and installed Runner fixtures."""

import os
import signal
import subprocess
from unittest.mock import Mock

import pytest

from tests.e2e.utils import runner_runtime


def test_runtime_reaps_leader_before_signalling_stdio_workers(monkeypatch, tmp_path):
    proc = Mock(pid=4412, returncode=None)
    proc.poll.side_effect = lambda: proc.returncode
    events = []
    proc.terminate.side_effect = lambda: events.append('terminate leader')

    def wait(timeout=None):
        proc.returncode = 0
        events.append('reap leader')

    def group_signal(pid, sig):
        assert pid == proc.pid
        events.append(sig)
        if sig == signal.SIGTERM:
            raise ProcessLookupError

    proc.wait.side_effect = wait
    launch = Mock(return_value=proc)
    monkeypatch.setattr(subprocess, 'Popen', launch)
    monkeypatch.setattr(os, 'killpg', group_signal, raising=False)
    with runner_runtime.start_plugin_runtime(tmp_path, (5400, 5401)) as child:
        assert child is proc and launch.call_args.kwargs['start_new_session']
        assert not events and proc.poll() is None
    assert events == ['terminate leader', 'reap leader', *([signal.SIGTERM] if os.name == 'posix' else [])]


def test_lifecycle_runtime_stops_each_generation_once(monkeypatch, tmp_path):
    from tests.e2e.test_artifact_lifecycle_soak import RuntimeProcess

    processes = [Mock(pid=pid, returncode=0) for pid in (4412, 4413)]
    for proc in processes:
        proc.poll.return_value = None
    launch = Mock(side_effect=processes)

    def group_signal(pid, sig):
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(subprocess, 'Popen', launch)
    monkeypatch.setattr(os, 'killpg', group_signal, raising=False)

    runtime = RuntimeProcess(tmp_path, (5400, 5401))
    for generation, proc in enumerate(processes, start=1):
        runtime.start()
        assert runtime.process is proc
        runtime.stop()
        runtime.stop()
        assert runtime.process is None
        proc.terminate.assert_called_once_with()
        proc.wait.assert_called_once()
        for stream in ('stdout', 'stderr'):
            log = launch.call_args.kwargs[stream]
            assert log.closed and log.name == str(tmp_path / f'soak-runtime-{generation}.{stream}.log')


@pytest.mark.parametrize(('already_exited', 'code'), [(True, 0), (True, 7), (False, 7)])
def test_unexpected_runtime_exit_is_not_a_clean_teardown(monkeypatch, tmp_path, already_exited, code):
    proc = Mock(pid=4412, returncode=code)
    proc.poll.return_value = code if already_exited else None
    monkeypatch.setattr(subprocess, 'Popen', Mock(return_value=proc))
    monkeypatch.setattr(os, 'killpg', Mock(side_effect=ProcessLookupError), raising=False)
    with pytest.raises(RuntimeError, match='Runtime did not exit cleanly'):
        with runner_runtime.start_plugin_runtime(tmp_path, (5400, 5401)):
            pass
    if already_exited:
        proc.terminate.assert_not_called()
    else:
        proc.terminate.assert_called_once_with()


def test_forced_runtime_shutdown_fails_the_fixture(monkeypatch, tmp_path):
    proc = Mock(pid=4412, returncode=0)
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired('runtime', 15), 0]
    monkeypatch.setattr(subprocess, 'Popen', Mock(return_value=proc))
    monkeypatch.setattr(os, 'killpg', Mock(), raising=False)
    with pytest.raises(RuntimeError, match='graceful=False'):
        with runner_runtime.start_plugin_runtime(tmp_path, (5400, 5401)):
            pass
    assert proc.wait.call_count == 2


def test_cleanup_preserves_the_original_failure(monkeypatch, tmp_path):
    proc = Mock(pid=4412)
    proc.poll.return_value = None
    proc.wait.side_effect = subprocess.TimeoutExpired('runtime', 5)
    monkeypatch.setattr(subprocess, 'Popen', Mock(return_value=proc))
    monkeypatch.setattr(os, 'killpg', Mock(), raising=False)
    with pytest.raises(ValueError, match='original failure') as caught:
        with runner_runtime.start_plugin_runtime(tmp_path, (5400, 5401)):
            raise ValueError('original failure')
    assert 'Runtime cleanup' in caught.value.__notes__[0]
