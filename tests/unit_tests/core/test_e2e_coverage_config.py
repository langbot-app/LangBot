"""Keep subprocess coverage pointed at the generated E2E configuration."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from tests.e2e.utils.process_manager import LangBotProcess


def test_e2e_coverage_environment_uses_generated_config(tmp_path):
    process = Mock()
    process.poll.return_value = None
    project = tmp_path / 'project'
    project.mkdir()
    manager = LangBotProcess(project, tmp_path, collect_coverage=True)
    # start() opens real log files even when the child process is mocked.
    # Pair it with cleanup, without signalling any real operating-system PID.
    with (
        patch('subprocess.Popen', return_value=process) as popen,
        patch('httpx.get') as get,
        patch('os.getpgid', return_value=1),
        patch('os.killpg'),
    ):
        get.return_value.status_code = 200
        try:
            assert manager.start()
            config = Path(popen.call_args.kwargs['env']['COVERAGE_PROCESS_START'])
            assert config.is_file()
            assert f'--rcfile={config}' in popen.call_args.args[0]
        finally:
            manager.stop()
        assert manager._stdout_file is None
        assert manager._stderr_file is None


@pytest.mark.parametrize(
    ('before', 'graceful', 'code'),
    [(None, False, -9), (None, False, 0), (None, True, -15), (None, True, 1), (0, True, 0)],
)
def test_clean_exit_rejects_forced_nonzero_and_premature_exits(tmp_path, before, graceful, code):
    manager = LangBotProcess(tmp_path, tmp_path)
    manager.process = Mock(returncode=code)
    manager.process.poll.return_value = before
    with patch.object(manager, 'stop', return_value=graceful) as stop:
        with pytest.raises(AssertionError, match='Core did not exit cleanly'), manager.require_clean_exit(timeout=20):
            pass
        stop.assert_called_once_with(timeout=20)


def test_clean_exit_preserves_first_failure(tmp_path):
    manager = LangBotProcess(tmp_path, tmp_path)
    manager.process = Mock(returncode=-9)
    manager.process.poll.return_value = None
    with patch.object(manager, 'stop', return_value=False) as stop:
        with pytest.raises(ValueError, match='browser failed') as error, manager.require_clean_exit(timeout=30):
            raise ValueError('browser failed')
        stop.assert_called_once_with(timeout=30)
        assert 'Core did not exit cleanly: -9' in error.value.__notes__[0]
