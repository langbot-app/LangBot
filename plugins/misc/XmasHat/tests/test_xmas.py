"""XmasHat listener: triggers, avatar sources, response parsing, group switch.

HTTP is served by ``httpx.MockTransport``, so the suite needs no network.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
from pathlib import Path

import httpx

from langbot_plugin.api.entities.builtin.platform import message as pm

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    'xmas_listener', PLUGIN_ROOT / 'components' / 'event_listener' / 'xmas.py'
)
xmas = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(xmas)

AVATAR = b'\xff\xd8' + b'A' * 5000
PLACEHOLDER = b'\xff\xd8' + b'B' * 1000
EDITED = base64.b64encode(b'edited-image').decode()


class Host:
    """Stands in for the plugin object and the HTTP world."""

    def __init__(self, config, adapter='qqofficial-omni'):
        self.config = config
        self.adapter = adapter
        self.storage: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []

    def get_config(self):
        return self.config

    async def get_bot_info(self, bot_uuid):
        return {'adapter': self.adapter, 'adapter_config': {'appid': '102129809'}}

    async def get_plugin_storage(self, key):
        if key not in self.storage:
            raise KeyError(key)
        return self.storage[key]

    async def set_plugin_storage(self, key, value):
        self.storage[key] = value

    async def delete_plugin_storage(self, key):
        self.storage.pop(key, None)

    def transport(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host.endswith('qlogo.cn'):
            body = PLACEHOLDER if '00000000' in str(request.url) else AVATAR
            return httpx.Response(200, content=body, headers={'content-type': 'image/jpeg'})
        if request.url.path.endswith('/chat/completions'):
            content = f'![image](data:image/jpeg;base64,{EDITED})'
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': content}}]})
        return httpx.Response(404)


class Event:
    def __init__(self, text, chain, sender='0056F362B56476C5E88C604FD92137CD', group='G1'):
        self.text_message = text
        self.message_chain = pm.MessageChain(chain)
        self.sender_id = sender
        self.launcher_id = group


class Ctx:
    def __init__(self, event):
        self.event = event
        self.prevented = False
        self.replies: list[list] = []

    def prevent_default(self):
        self.prevented = True

    def prevent_postorder(self):
        pass

    async def get_bot_uuid(self):
        return 'bot-1'

    async def reply(self, chain):
        self.replies.append(list(chain))


def make(host, monkeypatch):
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(host.transport)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(xmas.httpx, 'AsyncClient', client)
    listener = xmas.XmasHatListener()
    listener.plugin = host
    return listener


BASE = {'api_key': 'k', 'keywords': ['圣诞帽'], 'waiting_text': 'wait', 'done_text': 'done', 'cooldown_seconds': 0}


def at(text=''):
    return [pm.At(target='justbot')] + ([pm.Plain(text=text)] if text else [])


def run(listener, event, is_group=True):
    ctx = Ctx(event)
    asyncio.run(listener._handle(ctx, is_group=is_group))
    return ctx


def texts(ctx):
    return [c.text for chain in ctx.replies for c in chain if isinstance(c, pm.Plain)]


def images(ctx):
    return [c.base64 for chain in ctx.replies for c in chain if isinstance(c, pm.Image)]


def test_qq_official_avatar_gets_hat(monkeypatch):
    host = Host(dict(BASE))
    ctx = run(make(host, monkeypatch), Event('', at()))
    assert ctx.prevented
    assert texts(ctx) == ['wait', 'done']
    assert images(ctx) == [f'data:image/jpeg;base64,{EDITED}']
    avatar_url = str(host.requests[0].url)
    assert avatar_url == 'https://q.qlogo.cn/qqapp/102129809/0056F362B56476C5E88C604FD92137CD/640'
    body = json.loads(host.requests[1].content)
    assert body['model'] == 'gemini-3.1-flash-image-preview'
    assert body['messages'][0]['content'][1]['image_url']['url'].startswith('data:image/jpeg;base64,')
    assert host.requests[1].headers['authorization'] == 'Bearer k'


def test_user_image_is_used_instead_of_avatar(monkeypatch):
    host = Host(dict(BASE))
    chain = at('圣诞帽') + [pm.Image(base64='data:image/png;base64,QUJD')]
    ctx = run(make(host, monkeypatch), Event('圣诞帽', chain))
    assert images(ctx)
    assert all('qlogo' not in str(r.url) for r in host.requests)
    body = json.loads(host.requests[0].content)
    assert body['messages'][0]['content'][1]['image_url']['url'] == 'data:image/png;base64,QUJD'


def test_placeholder_avatar_asks_for_image(monkeypatch):
    host = Host(dict(BASE))
    ctx = run(make(host, monkeypatch), Event('', at(), sender='00000000000000000000000000000000'))
    assert not images(ctx)
    assert '发一张图片' in texts(ctx)[-1]


def test_onebot_avatar_url(monkeypatch):
    host = Host(dict(BASE), adapter='aiocqhttp')
    run(make(host, monkeypatch), Event('', at(), sender='10001'))
    assert str(host.requests[0].url) == 'https://q1.qlogo.cn/g?b=qq&nk=10001&s=640'


def test_other_text_is_left_to_the_pipeline(monkeypatch):
    host = Host(dict(BASE))
    ctx = run(make(host, monkeypatch), Event('你好', at('你好')))
    assert not ctx.prevented and not ctx.replies and not host.requests


def test_private_keyword_triggers_and_other_text_does_not(monkeypatch):
    host = Host(dict(BASE))
    listener = make(host, monkeypatch)
    assert images(run(listener, Event('圣诞帽', [pm.Plain(text='圣诞帽')]), is_group=False))
    assert not run(listener, Event('hi', [pm.Plain(text='hi')]), is_group=False).prevented


def test_always_groups(monkeypatch):
    host = Host(dict(BASE, always_groups=['DEMO']))
    assert images(run(make(host, monkeypatch), Event('你好', at('你好'), group='DEMO')))


def test_group_switch(monkeypatch):
    host = Host(dict(BASE))
    listener = make(host, monkeypatch)
    assert not run(listener, Event('你好', at('你好'))).prevented
    on = run(listener, Event(' 开启圣诞帽模式', at('开启圣诞帽模式')))
    assert on.prevented and '已开启' in texts(on)[0]
    assert host.storage == {'always_group:bot-1:G1': b'1'}
    assert images(run(listener, Event('你好', at('你好'))))
    assert not run(listener, Event('你好', at('你好'), group='G2')).prevented
    run(listener, Event('关闭圣诞帽模式', at('关闭圣诞帽模式')))
    assert host.storage == {}
    assert not run(listener, Event('你好', at('你好'))).prevented


def test_cooldown(monkeypatch):
    host = Host(dict(BASE, cooldown_seconds=60))
    listener = make(host, monkeypatch)
    assert images(run(listener, Event('', at())))
    second = run(listener, Event('', at()))
    assert not images(second) and '秒后再来' in texts(second)[0]


def test_model_failure_gives_friendly_reply(monkeypatch):
    host = Host(dict(BASE))
    original = host.transport

    def failing(request):
        if request.url.path.endswith('/chat/completions'):
            host.requests.append(request)
            return httpx.Response(500, text='upstream down')
        return original(request)

    host.transport = failing
    ctx = run(make(host, monkeypatch), Event('', at()))
    assert not images(ctx)
    assert texts(ctx)[-1].startswith('😵')
    assert sum(r.url.path.endswith('/chat/completions') for r in host.requests) == 2


def test_extract_image_formats():
    assert (
        xmas._extract_image({'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AA'}}]})
        == 'data:image/png;base64,AA'
    )
    assert (
        xmas._extract_image({'content': '', 'images': [{'image_url': {'url': 'data:image/png;base64,BB'}}]})
        == 'data:image/png;base64,BB'
    )
    assert xmas._extract_image({'content': 'here https://cdn.example/x.png'}) == 'https://cdn.example/x.png'
    assert xmas._extract_image({'content': 'sorry'}) is None
