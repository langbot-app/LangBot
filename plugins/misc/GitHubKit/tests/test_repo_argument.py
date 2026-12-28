"""A repository may be given as ``owner/repo`` or as any link inside it."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from main import _norm_repo  # noqa: E402


@pytest.mark.parametrize(
    'value',
    [
        'langbot-app/LangBot',
        ' langbot-app/LangBot/ ',
        'https://github.com/langbot-app/LangBot',
        'https://github.com/langbot-app/LangBot/',
        'https://github.com/langbot-app/LangBot.git',
        'http://www.github.com/langbot-app/LangBot',
        'https://github.com/langbot-app/LangBot/issues',
        'https://github.com/langbot-app/LangBot/pull/4020/files',
        'https://github.com/langbot-app/LangBot/tree/master/plugins',
        'https://github.com/langbot-app/LangBot?tab=readme-ov-file',
        'https://github.com/langbot-app/LangBot#readme',
        'https://api.github.com/repos/langbot-app/LangBot',
        'github.com/langbot-app/LangBot',
        'github.com/langbot-app/LangBot/releases',
        'git@github.com:langbot-app/LangBot.git',
        'ssh://git@github.com/langbot-app/LangBot.git',
        'ssh://git@ssh.github.com:443/langbot-app/LangBot.git',
    ],
)
def test_repo_is_read_from_every_common_form(value: str) -> None:
    assert _norm_repo(value) == 'langbot-app/LangBot'


@pytest.mark.parametrize(
    'value',
    ['', None, 'LangBot', 'https://github.com', 'https://github.com/langbot-app', 'a/b/c', '/LangBot', 'https://['],
)
def test_anything_else_is_refused(value: str | None) -> None:
    assert _norm_repo(value) == ''


@pytest.mark.parametrize(
    'value',
    [
        'https://gitlab.com/acme/foo',
        'https://gitlab.com/acme/foo/issues',
        'https://git.example.com/acme/foo.git',
        'https://notgithub.com/acme/foo',
        'https://github.com.example.com/acme/foo',
        'https://github.com@example.com/acme/foo',
        'https://example.com/github.com/acme/foo',
        'https://gist.github.com/acme/foo',
        'https://api.github.com/users/acme/repos',
        'ssh://git@gitlab.com/acme/foo.git',
        'ssh://git@gitlab.com:22/acme/foo.git',
        'git://gitlab.com/acme/foo.git',
        'git@gitlab.com:acme/foo.git',
    ],
)
def test_a_repository_on_another_host_is_refused(value: str) -> None:
    # A repository of the same name on GitHub may be a different project.
    assert _norm_repo(value) == ''
