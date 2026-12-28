"""Pull request event lines must fit the payload that GitHub sends now.

Since October 2025 the ``pull_request`` of a ``PullRequestEvent`` holds only
``url``, ``id``, ``number``, ``head`` and ``base`` (GitHub changelog 2025-08-08,
"Upcoming changes to GitHub Events API payloads"), and a merge arrives as the
action ``merged``. The payload below follows
``GET /repos/langbot-app/LangBot/events`` as read on 2026-12-28.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from main import _format_event  # noqa: E402


def _pull_request(action: str, **extra) -> dict:
    return {
        'type': 'PullRequestEvent',
        'actor': {'login': 'huanghuoguoguo'},
        'payload': {
            'action': action,
            'number': 4010,
            'pull_request': {'number': 4010, 'head': {}, 'base': {}, **extra},
        },
    }


@pytest.mark.parametrize(
    ('action', 'en', 'zh'),
    [
        ('opened', 'opened', '开启'),
        ('closed', 'closed', '关闭'),
        ('merged', 'merged', '合并'),
        ('reopened', 'reopened', '重新开启'),
    ],
)
def test_current_api_pull_request_line(action: str, en: str, zh: str) -> None:
    event = _pull_request(action)
    assert _format_event('en_US', 'o/r', event) == f'  \U0001f500 huanghuoguoguo {en} PR #4010'
    assert _format_event('zh_Hans', 'o/r', event) == f'  \U0001f500 huanghuoguoguo {zh}了 PR #4010'


def test_payload_with_a_title_keeps_it() -> None:
    event = _pull_request('closed', title='Fix login', merged=True)
    assert _format_event('en_US', 'o/r', event) == '  \U0001f500 huanghuoguoguo merged PR #4010: Fix login'
    assert _format_event('zh_Hans', 'o/r', event) == '  \U0001f500 huanghuoguoguo 合并了 PR #4010：Fix login'
