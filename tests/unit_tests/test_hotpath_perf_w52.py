from __future__ import annotations

import re
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize('path', ['', 'fixture12-and-003', 'no digits', '1.2.30'])
def test_text_to_image_digit_index_matches_dynamic_regex(path: str):
    from langbot.pkg.pipeline.longtext.strategies.image import Text2ImageStrategy

    expected = [[match.group(0), match.start()] for match in re.finditer(r'\d+', path)]

    assert Text2ImageStrategy.indexNumber(object(), path) == expected


def test_skill_artifact_reference_scan_matches_dynamic_regex():
    from langbot.pkg.provider.tools.loaders import skill
    from langbot_plugin.box.models import ARTIFACT_MOUNT_ROOT

    digest = 'a' * 64
    query = SimpleNamespace(
        variables={
            skill.ACTIVATED_SKILLS_KEY: {
                'fixture-skill': {'name': 'fixture-skill', 'revision': f'sha256:{digest}'},
            }
        }
    )
    text = f'run {ARTIFACT_MOUNT_ROOT}/{digest} now'

    expected_paths = re.findall(re.escape(ARTIFACT_MOUNT_ROOT) + r'/[a-f0-9]{64}', text)
    assert expected_paths == [f'{ARTIFACT_MOUNT_ROOT}/{digest}']
    assert skill.find_referenced_skill_names(text, query) == ['fixture-skill']


@pytest.mark.parametrize(
    ('content', 'bot_name'),
    [
        ('  @FixtureBot hello  ', 'FixtureBot'),
        ('@a.b\tmessage @a.b', 'a.b'),
        ('prefix @FixtureBot', 'FixtureBot'),
        ('@FixtureBot\nsecond', 'FixtureBot'),
    ],
)
def test_wecombot_mention_cleanup_matches_dynamic_regex(content: str, bot_name: str):
    from langbot.pkg.platform.adapters.wecombot.message_converter import _strip_bot_mention

    expected = re.sub(rf'(?<!\S)@{re.escape(bot_name)}(?=\s|$)', '', content).strip()

    assert _strip_bot_mention(content, bot_name) == expected


def test_wecombot_mention_cache_is_bounded():
    from langbot.pkg.platform.adapters.wecombot.message_converter import _bot_mention_pattern

    _bot_mention_pattern.cache_clear()
    for index in range(256):
        _bot_mention_pattern(f'fixture-{index}')

    assert _bot_mention_pattern.cache_info().maxsize == 128
    assert _bot_mention_pattern.cache_info().currsize <= 128


@pytest.mark.parametrize('path', ['fixture/file.txt', 'C:/fixture/file.txt', 'z:/', '/absolute', ''])
def test_rag_windows_path_check_matches_dynamic_regex(path: str):
    from langbot.pkg.rag.service import runtime

    assert bool(runtime._WINDOWS_ABSOLUTE_PATH_PATTERN.match(path)) == bool(re.match(r'^[A-Za-z]:/', path))


@pytest.mark.parametrize(
    'content',
    [
        'plain fixture answer',
        '<think>fixture reasoning</think>answer',
        '<THINK>fixture reasoning</THINK>answer',
        'answer<think>unfinished reasoning',
        'answer</think>',
    ],
)
def test_runner_visible_auto_reply_matches_dynamic_regex(content: str):
    from langbot.pkg.agent.runner.orchestrator import _visible_auto_reply_text

    visible = re.sub(r'<think>.*?(?:</think>|$)', '', content, flags=re.IGNORECASE | re.DOTALL)
    expected = visible
    for size in range(min(7, len(visible)), 0, -1):
        if any(tag.startswith(visible[-size:].lower()) for tag in ('<think>', '</think>')):
            expected = visible[:-size]
            break

    assert _visible_auto_reply_text(content) == expected
