"""Every built-in platform says whether a bot may write first."""

import pathlib
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import yaml

from langbot.pkg.api.application import reminders
from langbot.pkg.platform.proactive import CHECKED, platform_key, proactive_info, proactive_summary

PLATFORM = pathlib.Path(__file__).resolve().parents[3] / 'src/langbot/pkg/platform'


def adapter_names():
    names = set()
    for manifest in list((PLATFORM / 'adapters').glob('*/manifest.yaml')) + list((PLATFORM / 'sources').glob('*.yaml')):
        data = yaml.safe_load(manifest.read_text())
        if data.get('kind') == 'MessagePlatformAdapter':
            names.add(data['metadata']['name'])
    return names


def test_every_built_in_adapter_has_an_entry():
    names = adapter_names()
    assert len(names) > 15
    missing = sorted(name for name in names if platform_key(name) is None)
    assert missing == []


def test_name_forms_map_to_one_entry():
    assert (
        platform_key('qqofficial-omni') == platform_key('qqofficial') == platform_key('qqofficial-eba') == 'qqofficial'
    )
    assert platform_key('onebot-v11') == 'aiocqhttp'
    assert platform_key('wechatpad') == platform_key('openclaw_weixin') == 'personal_wechat'
    assert platform_key('some-plugin-adapter') is None
    assert platform_key(None) is None


def test_entries_are_complete():
    for name in adapter_names():
        info = proactive_info(name)
        assert info['level'] in ('yes', 'limited')
        assert info['notes'], name
        for note in info['notes']:
            assert {'en_US', 'zh_Hans', 'zh_Hant', 'ja_JP'} <= set(note), name
        assert info['source'] is None or info['source'].startswith('https://')
        assert date.fromisoformat(info['checked']).isoformat() == info['checked'], name
    # Individual platforms may override the default review date.
    assert proactive_info('custom') == {'level': 'unknown', 'notes': [], 'source': None, 'checked': CHECKED}


def test_summary_picks_a_language_and_falls_back():
    zh = proactive_summary('wecomcs-omni', 'zh_Hans')
    assert zh['level'] == 'limited' and '48 小时' in zh['notes'][0]
    assert proactive_summary('wecomcs-omni', 'xx_XX')['notes'][0].startswith('Only within 48 hours')


async def test_reminders_on_limited_platforms_tell_the_model():
    def bot_with(adapter):
        return AsyncMock(return_value=SimpleNamespace(bot_entity=SimpleNamespace(adapter=adapter)))

    ap = SimpleNamespace(platform_mgr=SimpleNamespace(get_bot_by_uuid=bot_with('wecomcs-omni')))
    delivery = await reminders._delivery(ap, object(), 'bot')
    assert delivery['proactive_messages'] == 'limited' and delivery['notes']
    ap.platform_mgr.get_bot_by_uuid = bot_with('telegram-omni')
    assert (await reminders._delivery(ap, object(), 'bot'))['proactive_messages'] == 'limited'
    ap.platform_mgr.get_bot_by_uuid = bot_with('lark-omni')
    assert await reminders._delivery(ap, object(), 'bot') is None
    ap.platform_mgr.get_bot_by_uuid = AsyncMock(side_effect=RuntimeError('gone'))
    assert await reminders._delivery(ap, object(), 'bot') is None
