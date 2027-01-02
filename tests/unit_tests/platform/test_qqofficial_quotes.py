"""Messages quoting another one carry the quoted text and images to the Runner."""

import base64
from types import SimpleNamespace

import pytest

import langbot.pkg.core.app  # noqa: F401 -- initialize legacy platform registration
from langbot.libs.qq_official_api.api import QQOfficialClient
from langbot.libs.qq_official_api.qqofficialevent import QQOfficialEvent
from langbot.pkg.agent.runner import input_media
from langbot.pkg.platform.adapters.qqofficial.message_converter import QQOfficialMessageConverter
from langbot.pkg.utils import image
from langbot_plugin.api.entities.builtin.platform import message

DATA_URL = 'data:image/png;base64,' + base64.b64encode(b'png').decode()
pytestmark = pytest.mark.asyncio


def payload(**overrides):
    return {
        'id': 'message-one',
        'group_openid': 'group-one',
        'timestamp': '2026-12-31T17:58:20+08:00',
        'content': ' configure this for me',
        'author': {'member_openid': 'member-one'},
        'message_type': 103,
        'msg_elements': [
            {
                'msg_idx': 'REFIDX_one',
                'content': 'can you enable these?',
                'attachments': [
                    {'content_type': 'image/png', 'url': 'https://qq.example/one.png'},
                    {'content_type': 'image/png', 'url': 'qq.example/two.png'},
                    {'content_type': 'file', 'url': 'https://qq.example/three.zip'},
                ],
            }
        ],
        **overrides,
    }


async def convert(monkeypatch, data, event_type='GROUP_AT_MESSAGE_CREATE', download_error=None):
    async def download(pic_url, content_type):
        if download_error:
            raise download_error
        return DATA_URL

    monkeypatch.setattr(image, 'get_qq_official_image_base64', download)
    monkeypatch.setattr('socket.getaddrinfo', lambda *_: [(0, 0, 0, '', ('8.8.8.8', 443))])
    client = SimpleNamespace(
        app_id='fixture-app',
        _parse_quoted_message=QQOfficialClient._parse_quoted_message,
    )
    parsed = await QQOfficialClient.get_message(client, {'t': event_type, 'id': 'event-one', 'd': data})
    return await QQOfficialMessageConverter.target2yiri(QQOfficialEvent.from_payload(parsed))


def quotes(chain):
    return [component for component in chain if isinstance(component, message.Quote)]


@pytest.mark.parametrize('event_type', ['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE', 'C2C_MESSAGE_CREATE'])
async def test_quoted_text_and_images_reach_the_runner_input(monkeypatch, event_type):
    chain = await convert(monkeypatch, payload(), event_type)
    (quote,) = quotes(chain)
    assert quote.id == 'REFIDX_one'
    assert [item.url for item in quote.origin if isinstance(item, message.Image)] == [
        'https://qq.example/one.png',
        'https://qq.example/two.png',
    ]

    rendered = input_media.render_input(chain, include_quotes=True)
    text = ''.join(item.text for item in rendered.contents if item.type == 'text')
    assert '[quoted message]\ncan you enable these?' in text
    assert text.endswith('[/quoted message] configure this for me')
    assert len(rendered.media) == 2
    # Trigger rules and commands only see what the sender wrote.
    assert rendered.plain_text == ' configure this for me'


async def test_quoted_images_stay_separate_from_current_attachments(monkeypatch):
    data = payload(
        attachments=[
            {'content_type': 'file', 'filename': 'report.pdf', 'url': 'https://qq.example/report.pdf'},
            {'content_type': 'image/png', 'url': 'https://qq.example/current.png'},
        ]
    )
    quoted = data['msg_elements'][0]['attachments']
    quoted[1]['url'] = '//qq.example/two.png'
    quoted.insert(1, {'content_type': 'image/png', 'url': 42})
    chain = await convert(monkeypatch, data, 'GROUP_MESSAGE_CREATE')
    assert '[QQ attachment unavailable]' in str(chain[1].origin)
    assert [type(item) for item in chain] == [message.Source, message.Quote, message.File, message.Image, message.Plain]
    assert [item.url for item in chain[1].origin if isinstance(item, message.Image)] == [
        'https://qq.example/one.png',
        'https://qq.example/two.png',
    ]
    assert chain[2].name == 'report.pdf'
    assert chain[3].url == 'https://qq.example/current.png'
    assert chain[4].text == data['content']


async def test_quoted_image_without_text_survives_a_failed_download(monkeypatch):
    element = {'content': '', 'attachments': [{'content_type': 'image/png', 'url': 'https://qq.example/one.png'}]}
    chain = await convert(monkeypatch, payload(msg_elements=[element]), download_error=OSError('expired'))
    (quote,) = quotes(chain)
    assert [type(item) for item in quote.origin] == [message.Image]
    assert quote.origin[0].url == 'https://qq.example/one.png'


@pytest.mark.parametrize(
    'overrides',
    [
        {'message_type': 0},
        {'msg_elements': None},
        {'msg_elements': []},
        {'msg_elements': [None]},
        {'msg_elements': [{'content': ' ', 'attachments': None}]},
    ],
)
async def test_messages_without_quoted_content_have_no_quote(monkeypatch, overrides):
    chain = await convert(monkeypatch, payload(**overrides))
    assert quotes(chain) == []
    assert [item.text for item in chain if isinstance(item, message.Plain)] == [' configure this for me']
