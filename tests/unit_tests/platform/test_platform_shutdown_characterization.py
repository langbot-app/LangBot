import asyncio
import ast
import base64
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.context import (
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
    ExecutionContext,
)
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.platform.botmgr import PlatformManager, RuntimeBot
from langbot.pkg.platform import credential_setup
from langbot.pkg.platform.sources.legacy.gewechat import GewechatMessageConverter
from langbot.pkg.platform.sources.legacy.nakuru import NakuruProjectMessageConverter
from langbot.pkg.platform.sources.legacy import nakuru as nakuru_module
import langbot_plugin.api.entities.builtin.platform.message as platform_message


def official_message_converter():
    """Load the converter portion while avoiding the legacy adapter class import.

    The frozen adapter class contains unannotated Pydantic attributes on current
    Pydantic versions. Its converter is independent and remains a supported
    compatibility boundary.
    """
    path = Path(__file__).parents[3] / 'src/langbot/pkg/platform/sources/legacy/qqbotpy.py'
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    prefix = [node for node in tree.body if not (isinstance(node, ast.ClassDef) and node.name == 'OfficialAdapter')]
    namespace = {
        '__name__': 'langbot.pkg.platform.sources.legacy.qqbotpy',
        '__package__': 'langbot.pkg.platform.sources.legacy',
    }
    exec(compile(ast.Module(body=prefix, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace['OfficialMessageConverter']


def request_context(account='account-1', workspace='workspace-1'):
    return RequestContext(
        instance_uuid='instance-1',
        placement_generation=2,
        request_id='request-1',
        auth_type='account',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=account),
        workspace=WorkspaceContext(workspace, 'membership-1', 'owner', frozenset()),
    )


def bot_entity(enabled=True):
    return Bot(
        uuid='bot-1',
        workspace_uuid='workspace-1',
        name='Test',
        description='',
        adapter='test',
        adapter_config={},
        enable=enabled,
    )


@pytest.mark.asyncio
async def test_runtime_bot_shutdown_kills_adapter_once_and_cancels_task():
    task_mgr = SimpleNamespace(cancel_task=Mock())
    adapter = SimpleNamespace(kill=AsyncMock(return_value=True))
    ap = SimpleNamespace(task_mgr=task_mgr)
    runtime = RuntimeBot(
        ap, bot_entity(), adapter, Mock(), ExecutionContext('instance-1', 'workspace-1', 2, bot_uuid='bot-1')
    )
    runtime.task_wrapper = SimpleNamespace(id='task-1', task=asyncio.current_task())

    await runtime.shutdown()
    await runtime.shutdown()

    adapter.kill.assert_awaited_once()
    task_mgr.cancel_task.assert_called_once_with('task-1')
    assert runtime._shutdown_complete is True


@pytest.mark.asyncio
async def test_runtime_bot_shutdown_waits_for_and_cancels_non_current_adapter_task():
    adapter_task = asyncio.create_task(asyncio.Event().wait())
    task_mgr = SimpleNamespace(cancel_task=Mock(side_effect=lambda _task_id: adapter_task.cancel()))
    runtime = RuntimeBot(
        SimpleNamespace(task_mgr=task_mgr),
        bot_entity(),
        SimpleNamespace(kill=AsyncMock(return_value=True)),
        Mock(),
        ExecutionContext('instance-1', 'workspace-1', 2, bot_uuid='bot-1'),
    )
    runtime.task_wrapper = SimpleNamespace(id='task-2', task=adapter_task)

    await runtime.shutdown()

    assert adapter_task.cancelled()
    task_mgr.cancel_task.assert_called_once_with('task-2')


@pytest.mark.asyncio
async def test_platform_manager_shutdown_stops_enabled_bots_and_cancels_scope():
    enabled = SimpleNamespace(enable=True, shutdown=AsyncMock())
    disabled = SimpleNamespace(enable=False, shutdown=AsyncMock())
    proxy = SimpleNamespace(enable=True, shutdown=AsyncMock())
    ap = SimpleNamespace(task_mgr=SimpleNamespace(cancel_by_scope=Mock()), message_policy_mgr=Mock())
    manager = PlatformManager(ap)
    manager.bots = [enabled, disabled]
    manager.websocket_proxy_bots = {'workspace-proxy': proxy}

    await manager.shutdown()

    enabled.shutdown.assert_awaited_once()
    proxy.shutdown.assert_awaited_once()
    disabled.shutdown.assert_not_awaited()
    assert manager.bots == []
    assert manager.websocket_proxy_bots == {}
    ap.task_mgr.cancel_by_scope.assert_called_once()


@pytest.mark.asyncio
async def test_platform_manager_shutdown_isolates_one_bot_failure():
    bad = SimpleNamespace(enable=True, shutdown=AsyncMock(side_effect=RuntimeError('broken')))
    good = SimpleNamespace(enable=True, shutdown=AsyncMock())
    ap = SimpleNamespace(task_mgr=SimpleNamespace(cancel_by_scope=Mock()), message_policy_mgr=Mock(), logger=Mock())
    manager = PlatformManager(ap)
    manager.bots = [bad, good]

    await manager.shutdown()

    bad.shutdown.assert_awaited_once()
    good.shutdown.assert_awaited_once()
    ap.logger.warning.assert_called_once()


def test_credential_sessions_are_principal_scoped_and_expired_secrets_are_scrubbed(monkeypatch):
    owner = request_context()
    other = request_context(account='account-2')
    session = {'created_at': 0.0, 'app_secret': 'secret', 'client_secret': 'client', 'secret': 'bot-secret'}
    credential_setup._bind_session_scope(session, owner)
    sessions = {'session-1': session}

    assert credential_setup._get_owned_session(sessions, 'session-1', owner) is session
    assert credential_setup._get_owned_session(sessions, 'session-1', other) is None
    assert credential_setup._pop_owned_session(sessions, 'session-1', other) is None

    monkeypatch.setattr(time, 'time', lambda: 1000.0)
    assert credential_setup._sweep_credential_sessions([(sessions, 1)]) == 1
    assert sessions == {}
    assert session['app_secret'] is None
    assert session['client_secret'] is None
    assert session['secret'] is None


def test_credential_secret_decryption_rejects_bad_layout_and_round_trips():
    with pytest.raises(ValueError, match='Invalid encrypted credential layout'):
        credential_setup._decrypt_qqofficial_secret('AA==', b'0' * 32)
    with pytest.raises(ValueError, match='Malformed encrypted credential'):
        credential_setup._decrypt_qqofficial_secret('not-base64', b'0' * 32)

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = b'k' * 32
    nonce = b'n' * 12
    encrypted = nonce + AESGCM(key).encrypt(nonce, b'app-secret', None)
    encoded = base64.b64encode(encrypted).decode()
    assert credential_setup._decrypt_qqofficial_secret(encoded, key) == 'app-secret'

    tampered = bytearray(encrypted)
    tampered[-1] ^= 1
    with pytest.raises(ValueError, match='Failed to decrypt credential'):
        credential_setup._decrypt_qqofficial_secret(base64.b64encode(tampered).decode(), key)
    with pytest.raises(ValueError, match='Failed to decrypt credential'):
        credential_setup._decrypt_qqofficial_secret(encoded, b'x' * 32)


def test_credential_session_capacity_evicts_oldest_workspace_and_global_entries():
    owner = request_context()
    sessions = {}
    tasks = []
    for index in range(credential_setup._MAX_ADAPTER_SESSIONS_PER_WORKSPACE):
        task = SimpleNamespace(done=Mock(return_value=False), cancel=Mock())
        session = {'created_at': float(index), 'task': task}
        credential_setup._bind_session_scope(session, owner)
        sessions[f'workspace-{index}'] = session
        tasks.append(task)

    credential_setup._make_room_for_session(sessions, owner)

    assert 'workspace-0' not in sessions
    tasks[0].cancel.assert_called_once()

    global_sessions = {}
    for index in range(credential_setup._MAX_ADAPTER_SESSIONS):
        session = {'created_at': float(index), 'task': None}
        credential_setup._bind_session_scope(
            session, request_context(account=f'account-{index}', workspace=f'workspace-{index}')
        )
        global_sessions[f'global-{index}'] = session
    credential_setup._make_room_for_session(global_sessions, request_context(workspace='new-workspace'))
    assert 'global-0' not in global_sessions


@pytest.mark.asyncio
async def test_legacy_message_converters_preserve_core_text_and_mentions(monkeypatch):
    class FakeAt:
        def __init__(self, qq):
            self.qq = qq

    class FakeAtAll:
        pass

    class FakeImage:
        def __init__(self, url):
            self.url = url

        @classmethod
        def fromURL(cls, url):
            return cls(url)

    monkeypatch.setattr(nakuru_module.nkc, 'At', FakeAt)
    monkeypatch.setattr(nakuru_module.nkc, 'AtAll', FakeAtAll)
    monkeypatch.setattr(nakuru_module.nkc, 'Image', FakeImage)
    chain = platform_message.MessageChain(
        [
            platform_message.Plain(text='hello'),
            platform_message.At(target='user-1'),
            platform_message.AtAll(),
            platform_message.Image(url='https://example.com/image.png'),
        ]
    )
    gewechat = await GewechatMessageConverter.yiri2target(chain)
    official = official_message_converter().yiri2target(list(chain))
    nakuru = NakuruProjectMessageConverter.yiri2target(list(chain))

    assert gewechat == [
        {'type': 'text', 'content': 'hello'},
        {'type': 'at', 'target': 'user-1'},
        {'type': 'image', 'image': 'https://example.com/image.png'},
    ]
    assert {'type': 'at', 'content': ''} in official
    assert {'type': 'image', 'content': 'https://example.com/image.png'} in official
    assert len(official) == 3
    assert getattr(nakuru[0], 'text', None) == 'hello'
    assert any(isinstance(item, FakeAt) for item in nakuru)
    assert any(isinstance(item, FakeAtAll) for item in nakuru)
    assert any(isinstance(item, FakeImage) for item in nakuru)
    round_trip = NakuruProjectMessageConverter.target2yiri(nakuru, message_id=9)
    assert any(isinstance(item, platform_message.At) for item in round_trip)
    assert any(isinstance(item, platform_message.AtAll) for item in round_trip)


@pytest.mark.asyncio
async def test_gewechat_target_conversion_preserves_group_at_all_and_text():
    converter = GewechatMessageConverter({})
    event = {
        'Wxid': 'bot-1',
        'Data': {
            'Content': {'string': 'user_1:\n@所有人 hello'},
            'FromUserName': {'string': 'room@chatroom'},
            'MsgType': 999,
            'PushContent': '',
            'MsgSource': '',
        },
    }

    chain = await converter.target2yiri(event, 'bot-1')

    assert any(isinstance(item, platform_message.AtAll) for item in chain)
    assert any(isinstance(item, platform_message.Unknown) for item in chain)


def test_legacy_converters_reject_invalid_input_and_extract_official_message_components():
    with pytest.raises(Exception, match='Unknown message type'):
        NakuruProjectMessageConverter.yiri2target(123)
    with pytest.raises(Exception, match='Unknown message type'):
        official_message_converter().yiri2target(123)

    message = SimpleNamespace(
        content='<@!bot>hello',
        attachments=[SimpleNamespace(content_type='image/png', url='https://example.com/a.png')],
        mentions=[SimpleNamespace(bot=False, id='user-1')],
    )
    chain = official_message_converter().extract_message_chain_from_obj(message, message_id='message-1')
    assert any(isinstance(item, platform_message.Image) for item in chain)
    assert any(isinstance(item, platform_message.At) for item in chain)
    assert any(isinstance(item, platform_message.Plain) and item.text == '<@!bot>hello' for item in chain)
