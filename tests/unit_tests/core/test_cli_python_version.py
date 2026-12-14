import sys
from types import SimpleNamespace

import pytest

from langbot import __main__ as cli
from langbot.pkg.utils import tiktoken_cache


@pytest.mark.parametrize(
    ('version', 'expected_exit'),
    [((3, 10, 20), 1), ((3, 11, 4), 1), ((3, 11, 5), 0), ((4, 0, 0), 1)],
)
def test_core_cli_python_version(version, expected_exit, monkeypatch, tmp_path, capsys):
    version_text = '.'.join(str(part) for part in version)
    monkeypatch.setattr(cli, 'sys', SimpleNamespace(version_info=version, version=version_text, exit=sys.exit))
    monkeypatch.setattr(sys, 'argv', ['langbot', '--help'])
    monkeypatch.setattr(tiktoken_cache, 'ensure_offline_tiktoken_cache', lambda path: None)
    data_root = tmp_path / 'data'
    monkeypatch.setenv('LANGBOT_DATA_ROOT', str(data_root))

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == expected_exit
    output = capsys.readouterr().out
    if expected_exit:
        assert f'需要 Python 3.11.5 或更高版本（低于 4.0），当前 Python 版本为： {version_text}' in output
        assert f'Python 3.11.5 or newer (below 4.0) is required. Current version: {version_text}' in output
        assert not data_root.exists()
    else:
        assert 'usage: langbot' in output
        assert data_root.is_dir()
