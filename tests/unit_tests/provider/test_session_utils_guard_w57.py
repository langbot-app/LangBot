"""Mutation guards for session retention, prompt construction, and utilities."""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

import langbot_plugin.api.entities.builtin.provider.message as provider_message
import langbot_plugin.api.entities.builtin.provider.prompt as provider_prompt
import langbot_plugin.api.entities.builtin.provider.session as provider_session

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.provider.session.sessionmgr import SessionManager
from langbot.pkg.utils import image, importutil, version


TEST_CONTEXT = ExecutionContext(
    instance_uuid='instance-fixture',
    workspace_uuid='workspace-fixture',
    placement_generation=7,
)


def _app(*, retention: dict | None = None):
    return SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'concurrency': {'session': 2},
                'system': {'session_retention': retention or {}},
            }
        )
    )


def _query(*, launcher_id='launcher-fixture', bot_uuid='bot-fixture'):
    return SimpleNamespace(
        launcher_type=provider_session.LauncherTypes.PERSON,
        launcher_id=launcher_id,
        sender_id='sender-fixture',
        bot_uuid=bot_uuid,
        _execution_context=TEST_CONTEXT,
    )


@pytest.mark.asyncio
async def test_direct_session_lookup_accepts_string_type_and_explicit_scope():
    manager = SessionManager(_app())

    first = await manager.get_session_by_launcher(
        TEST_CONTEXT,
        'bot-fixture',
        'person',
        'launcher-fixture',
        sender_id='sender-fixture',
        scope='conversation-fixture',
    )
    second = await manager.get_session_by_launcher(
        TEST_CONTEXT,
        'bot-fixture',
        provider_session.LauncherTypes.PERSON,
        'launcher-fixture',
        sender_id='sender-fixture',
        scope='conversation-fixture',
    )

    assert second is first
    assert first.launcher_type is provider_session.LauncherTypes.PERSON
    assert first.launcher_id == 'launcher-fixture'
    assert first.sender_id == 'sender-fixture'
    assert first.bot_uuid == 'bot-fixture'
    assert first._langbot_session_key == (
        'instance-fixture',
        'workspace-fixture',
        7,
        'bot-fixture',
        'person',
        'conversation-fixture',
    )
    assert first._semaphore._value == 2


@pytest.mark.asyncio
async def test_session_list_setter_keeps_legacy_and_indexed_sessions_consistent():
    manager = SessionManager(_app())
    indexed = await manager.get_session_by_launcher(TEST_CONTEXT, 'bot-fixture', 'person', 'indexed')
    legacy = provider_session.Session(
        launcher_type=provider_session.LauncherTypes.GROUP,
        launcher_id='legacy',
        sender_id='legacy-sender',
    )

    manager.session_list = [legacy, indexed]

    assert manager.session_list == [legacy, indexed]
    assert manager._session_keys_by_workspace == {'workspace-fixture': {indexed._langbot_session_key}}
    assert manager._session_expiry_heap == [
        (indexed._langbot_last_accessed, indexed._langbot_access_revision, indexed._langbot_session_key)
    ]


@pytest.mark.asyncio
async def test_conversation_retention_keeps_only_the_latest_configured_entries():
    manager = SessionManager(
        _app(retention={'max_conversations_per_session': 2}),
    )
    query = _query()
    session = await manager.get_session(query)

    first = await manager.get_conversation(query, session, [], 'pipeline-1', 'bot-fixture')
    second = await manager.get_conversation(query, session, [], 'pipeline-2', 'bot-fixture')
    third = await manager.get_conversation(
        query,
        session,
        [
            {'role': 'system', 'content': 'fixture system'},
            {'role': 'user', 'content': 'fixture user'},
        ],
        'pipeline-3',
        'bot-fixture',
    )

    assert first not in session.conversations
    assert session.conversations == [second, third]
    assert session.using_conversation is third
    assert third.prompt.name == 'default'
    assert [(message.role, message.content) for message in third.prompt.messages] == [
        ('system', 'fixture system'),
        ('user', 'fixture user'),
    ]


def test_trim_conversation_applies_round_and_message_boundaries_in_order():
    manager = SessionManager(_app(retention={'max_messages_per_conversation': 3}))
    conversation = provider_session.Conversation(
        prompt=provider_prompt.Prompt(name='fixture', messages=[]),
        messages=[
            provider_message.Message(role='user', content='u1'),
            provider_message.Message(role='assistant', content='a1'),
            provider_message.Message(role='user', content='u2'),
            provider_message.Message(role='assistant', content='a2'),
            provider_message.Message(role='user', content='u3'),
            provider_message.Message(role='assistant', content='a3'),
        ],
        pipeline_uuid='pipeline-fixture',
        bot_uuid='bot-fixture',
    )

    manager.trim_conversation_messages(conversation, max_rounds=2)

    assert [message.content for message in conversation.messages] == ['a2', 'u3', 'a3']


def test_trim_conversation_keeps_latest_user_round_for_zero_limit():
    manager = SessionManager(_app())
    conversation = provider_session.Conversation(
        prompt=provider_prompt.Prompt(name='fixture', messages=[]),
        messages=[
            provider_message.Message(role='user', content='old'),
            provider_message.Message(role='assistant', content='old-answer'),
            provider_message.Message(role='user', content='latest'),
            provider_message.Message(role='assistant', content='latest-answer'),
        ],
        pipeline_uuid='pipeline-fixture',
        bot_uuid='bot-fixture',
    )

    manager.trim_conversation_messages(conversation, max_rounds=0)

    assert [message.content for message in conversation.messages] == ['latest', 'latest-answer']


@pytest.mark.parametrize('error', [TypeError('missing'), FileNotFoundError('missing')])
def test_is_resource_dir_fails_closed_for_resource_lookup_errors(monkeypatch, error):
    def fail(_package):
        raise error

    monkeypatch.setattr(importutil.importlib.resources, 'files', fail)

    assert importutil.is_resource_dir('fixture') is False


def test_normalize_image_data_url_detects_png_mime_exactly():
    # A deterministic 1x1 PNG fixture, kept inline so the test has no files or network dependencies.
    png = (
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
    )

    assert image.normalize_image_data_url(png) == f'data:image/png;base64,{png}'


@pytest.mark.asyncio
async def test_image_decode_accepts_exact_limit_and_rejects_one_byte_over():
    exact = base64.b64encode(b'1234').decode()
    over = base64.b64encode(b'12345').decode()

    assert await image.decode_base64_limited(exact, max_bytes=4) == b'1234'
    with pytest.raises(ValueError, match='4-byte limit'):
        await image.decode_base64_limited(over, max_bytes=4)


@pytest.mark.asyncio
async def test_version_check_uses_the_first_release_as_latest():
    manager = version.VersionManager(SimpleNamespace())

    async def releases():
        return [{'tag_name': '4.11.9'}, {'tag_name': '4.12.0'}]

    manager.get_release_list = releases
    manager.get_current_version = lambda: '4.11.9'

    assert await manager.is_new_version_available() is False
