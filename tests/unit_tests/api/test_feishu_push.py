import base64
import hashlib
import hmac

import pytest

from langbot.pkg.api.http.service import feishu_push as push


@pytest.mark.parametrize('image', ['aW1n', 'data:image/png;base64,aW1n'])
def test_native_inline_image(image):
    chain, _ = push.convert_feishu_message(
        {'msg_type': 'langbot', 'content': {'message_chain': [{'type': 'Image', 'base64': image}]}}
    )
    assert chain[0]['base64'].startswith('data:image/')
    assert chain[0]['base64'].endswith(';base64,aW1n')


@pytest.mark.parametrize(
    'part',
    [
        {'type': 'File'},
        {'type': 'Image', 'base64': 'not base64'},
        {'type': 'Image', 'url': '', 'base64': 'aW1n'},
        {'type': 'Image', 'path': '', 'base64': 'aW1n'},
    ],
)
def test_reject_entire_native_chain(part):
    with pytest.raises(push.PushError, match=part['type']) as error:
        push.convert_feishu_message(
            {'msg_type': 'langbot', 'content': {'message_chain': [{'type': 'Plain', 'text': 'safe'}, part]}}
        )
    assert error.value.code == 9499


def test_rate_windows(monkeypatch):
    from langbot.pkg.api.http.service import session_push

    admission = session_push.PushAdmission()
    now = 0
    monkeypatch.setattr(session_push.time, 'monotonic', lambda: now)
    for now in range(20):
        for _ in range(5):
            admission.admit('first')
        with pytest.raises(push.PushError) as error:
            admission.admit('first')
        assert error.value.code == 11232
    now = 59
    with pytest.raises(push.PushError):
        admission.admit('first')
    admission.admit('second')
    now = 60
    admission.admit('first')


def test_mentions():
    chain, data = push.convert_feishu_message(
        {'msg_type': 'text', 'content': {'text': '<at user_id="all">all</at> <at user_id="123">Ada</at>'}}
    )
    assert chain == [{'type': 'AtAll'}, {'type': 'Plain', 'text': ' '}, {'type': 'Plain', 'text': '@Ada'}]
    assert data == {}


def test_post_locale_and_skipped_image():
    post = {
        'en_us': {'title': 'English', 'content': []},
        'zh_cn': {'title': '告警', 'content': [[{'tag': 'a', 'text': '详情', 'href': 'example'}, {'tag': 'img'}]]},
    }
    chain, data = push.convert_feishu_message({'msg_type': 'post', 'content': {'post': post}})
    assert chain == [{'type': 'Plain', 'text': '告警\n详情(example)'}]
    assert data['warning']


@pytest.mark.parametrize('version', [1, 2])
def test_card(version):
    container = {
        'elements': [
            {'tag': 'column_set', 'columns': [{'elements': [{'tag': 'markdown', 'content': 'down'}]}]},
            {
                'tag': 'action',
                'actions': [{'tag': 'button', 'text': {'tag': 'plain_text', 'content': 'Logs'}, 'url': 'example'}],
            },
        ]
    }
    card = {
        'header': {'title': {'tag': 'plain_text', 'content': 'CI'}},
        **(container if version == 1 else {'body': container}),
    }
    assert push.convert_feishu_message({'msg_type': 'interactive', 'card': card}) == (
        [{'type': 'Plain', 'text': 'CI\ndown\nLogs: example'}],
        {},
    )


@pytest.mark.parametrize(
    'body',
    [
        {'msg_type': 'image'},
        {'msg_type': 'share_chat'},
        {'msg_type': 'post'},
        {'msg_type': 'text', 'content': {'text': ' '}},
    ],
)
def test_bad_content(body):
    with pytest.raises(push.PushError) as exc:
        push.convert_feishu_message(body)
    assert exc.value.code == 9499


def test_signature(monkeypatch):
    monkeypatch.setattr(push.time, 'time', lambda: 10000)
    sign = base64.b64encode(hmac.new(b'10000\nexample', digestmod=hashlib.sha256).digest()).decode()
    body = {'timestamp': '10000', 'sign': sign}
    push.check_signature(body, 'example')
    with pytest.raises(push.PushError) as exc:
        push.check_signature(body, 'different')
    assert exc.value.code == 19021
    monkeypatch.setattr(push.time, 'time', lambda: 13601)
    with pytest.raises(push.PushError) as exc:
        push.check_signature(body, 'example')
    assert exc.value.code == 19021
