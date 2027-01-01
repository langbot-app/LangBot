"""Command dispatch through the pipeline entry point and a real admin lookup."""

from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.command import operator
from langbot.pkg.command.cmdmgr import CommandManager
from langbot.pkg.entity.persistence.bot import BotAdmin
from langbot_plugin.api.entities.builtin.command.context import CommandReturn
from langbot_plugin.api.entities.builtin.command.errors import CommandNotFoundError
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes, Session
from tests.factories import command_query


@pytest_asyncio.fixture
async def manager(monkeypatch):
    monkeypatch.setattr(operator, 'preregistered_operators', [])
    engine = create_async_engine('sqlite+aiosqlite://')
    try:
        async with engine.begin() as db:
            await db.run_sync(BotAdmin.__table__.create)
            await db.execute(
                BotAdmin.__table__.insert(),
                [
                    dict(workspace_uuid='ws', bot_uuid='bot', launcher_type='person', launcher_id='admin'),
                    dict(workspace_uuid='ws', bot_uuid='bot', launcher_type='group', launcher_id='group-only'),
                ],
            )
            app = SimpleNamespace(
                persistence_mgr=SimpleNamespace(execute_async=db.execute), plugin_connector=SimpleNamespace()
            )
            manager = CommandManager(app)
            await manager.initialize()
            yield manager
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(('sender', 'privilege'), [('admin', 2), ('member', 1)])
@pytest.mark.parametrize('bound', [None, ['author/draw']])
async def test_pipeline_delivers_scoped_command_and_streams_plugin_replies(manager, sender, privilege, bound):
    query = command_query(
        'draw cat blue',
        sender_id=sender,
        workspace_uuid='ws',
        bot_uuid='bot',
        instance_uuid='inst',
        placement_generation=4,
        query_uuid='query-a',
    )
    query.variables['_pipeline_bound_plugins'] = bound
    session = Session(launcher_type=LauncherTypes.PERSON, launcher_id=sender, sender_id=sender)
    connector = manager.ap.plugin_connector
    selected = None

    async def select(scope):
        nonlocal selected
        selected = scope

    async def discover(plugins):
        assert isinstance(selected, ExecutionContext)
        assert (
            selected.instance_uuid,
            selected.workspace_uuid,
            selected.placement_generation,
            selected.query_uuid,
        ) == ('inst', 'ws', 4, 'query-a')
        assert plugins == bound
        return [
            SimpleNamespace(
                metadata=SimpleNamespace(name='draw'), spec={'config': [{'name': 'style', 'default': 'plain'}]}
            )
        ]

    async def execute(context, plugins):
        assert plugins == bound
        assert context.privilege == privilege
        assert context.command == context.crt_command == 'draw'
        assert context.command_text == 'draw cat blue'
        assert context.full_command_text == '/draw cat blue'
        assert context.params == ['draw', 'cat', 'blue']
        assert context.crt_params == ['cat', 'blue']
        if 'config' in type(context).model_fields:
            assert context.config == {'style': 'plain'}
        yield CommandReturn(text='drawing')
        yield CommandReturn(text='done')

    connector.require_workspace_context = select
    connector.list_commands = discover
    connector.execute_command = execute
    results = manager.execute('draw cat blue', '/draw cat blue', query, session)
    assert [result.text async for result in results] == ['drawing', 'done']


@pytest.mark.asyncio
@pytest.mark.parametrize('text', ['test-command_123', '', '   '])
async def test_unknown_command_returns_one_error(manager, text):
    async def discover(plugins):
        return [SimpleNamespace(metadata=SimpleNamespace(name='other'))]

    manager.ap.plugin_connector.list_commands = discover
    session = Session(launcher_type=LauncherTypes.PERSON, launcher_id='user', sender_id='user')
    (result,) = [item async for item in manager.execute(text, '/' + text, command_query(text), session)]
    assert isinstance(result.error, CommandNotFoundError)
    assert result.error.message == f'未知命令: {text.strip()}'
    assert result.text is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'workspace, bot, launcher, sender, privilege',
    [
        ('ws', 'bot', 'room', 'admin', 2),
        ('ws', 'bot', 'admin', 'member', 1),
        ('ws', 'bot', 'admin', None, 1),
        ('ws', 'bot', 'room', 'group-only', 1),
        ('other', 'bot', 'room', 'admin', 1),
        ('ws', 'other', 'room', 'admin', 1),
    ],
)
async def test_group_privilege_belongs_to_the_sender_for_this_workspace_and_bot(
    manager, workspace, bot, launcher, sender, privilege
):
    query = SimpleNamespace(
        workspace_uuid=workspace,
        bot_uuid=bot,
        launcher_type=LauncherTypes.GROUP,
        launcher_id=launcher,
        sender_id=sender,
    )
    assert await manager.resolve_privilege(query) == privilege


@pytest.mark.asyncio
async def test_private_chat_falls_back_to_personal_launcher(manager):
    query = SimpleNamespace(
        workspace_uuid='ws', bot_uuid='bot', launcher_type=LauncherTypes.PERSON, launcher_id='admin', sender_id=None
    )
    assert await manager.resolve_privilege(query) == 2


def test_command_config_skips_context_without_sdk_field():
    class LegacyContext(BaseModel):
        command: str

    context = LegacyContext(command='draw')
    CommandManager._apply_command_config(
        context, SimpleNamespace(spec={'config': [{'name': 'style', 'default': 'plain'}]})
    )
    assert context.model_dump() == {'command': 'draw'}
