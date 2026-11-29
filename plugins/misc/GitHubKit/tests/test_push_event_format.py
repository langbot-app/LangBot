"""Push event lines must not claim a commit count that GitHub no longer sends.

Since October 2025 the GitHub Events API sends only ``before``, ``head``,
``push_id``, ``ref`` and ``repository_id`` for a ``PushEvent`` (GitHub changelog
2025-08-08, "Upcoming changes to GitHub Events API payloads"). The payloads
below were read from ``GET /repos/langbot-app/LangBot/events`` on 2026-11-29.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from main import _format_event  # noqa: E402


def _push(ref: str, **extra) -> dict:
    payload = {
        'repository_id': 575321313,
        'push_id': 52240975424,
        'ref': ref,
        'head': 'a7452e6bdc174c7559ad150b6629f6d6882f5c1e',
        'before': 'e09c785aaeb904dabf6ee5586e650110331f7f8d',
    }
    payload.update(extra)
    return {'type': 'PushEvent', 'actor': {'login': 'huanghuoguoguo'}, 'payload': payload}


def test_current_api_push_has_no_commit_count_en() -> None:
    line = _format_event('en_US', 'langbot-app/LangBot', _push('refs/heads/master'))
    assert line == '  \U0001f4e4 huanghuoguoguo pushed to master (a7452e6)'
    assert '0 commit' not in line


def test_current_api_push_has_no_commit_count_zh() -> None:
    line = _format_event('zh_Hans', 'langbot-app/LangBot', _push('refs/heads/master'))
    assert line == '  \U0001f4e4 huanghuoguoguo \u63a8\u9001\u5230 master\uff08a7452e6\uff09'
    assert '0' not in line


@pytest.mark.parametrize(
    ('ref', 'expected'),
    [
        ('refs/heads/feat/workflow', 'feat/workflow'),
        ('refs/heads/agent/langbot-codex-core/339d3280809f', 'agent/langbot-codex-core/339d3280809f'),
        ('refs/heads/fix/2502-native-write-schema', 'fix/2502-native-write-schema'),
        ('refs/tags/v4.11.9', 'v4.11.9'),
        ('refs/tags/release/4.11', 'release/4.11'),
    ],
)
def test_branch_name_keeps_slashes(ref: str, expected: str) -> None:
    line = _format_event('en_US', 'langbot-app/LangBot', _push(ref))
    assert f'pushed to {expected} (' in line


def test_payload_with_commits_keeps_the_count_and_message() -> None:
    event = _push(
        'refs/heads/feature/login',
        size=2,
        commits=[{'message': 'first'}, {'message': 'second line one\nsecond line two'}],
    )
    assert _format_event('en_US', 'o/r', event) == (
        '  \U0001f4e4 huanghuoguoguo pushed 2 commit(s) to feature/login: second line one'
    )


def test_payload_with_size_only_keeps_the_count() -> None:
    event = _push('refs/heads/master', size=3)
    assert _format_event('en_US', 'o/r', event) == '  \U0001f4e4 huanghuoguoguo pushed 3 commit(s) to master'
