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
from tests.factories import text_chain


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


@pytest.mark.asyncio
async def test_legacy_message_converters_preserve_core_text_and_mentions():
    chain = text_chain('hello')
    gewechat = await GewechatMessageConverter.yiri2target(chain)
    official = official_message_converter().yiri2target(list(chain))
    nakuru = NakuruProjectMessageConverter.yiri2target(list(chain))

    assert gewechat == [{'type': 'text', 'content': 'hello'}]
    assert official == [{'type': 'text', 'content': 'hello'}]
    assert getattr(nakuru[0], 'text', None) == 'hello'
