"""Command prefixes are a per-message snapshot shared with plugins."""

from types import SimpleNamespace

from pydantic import TypeAdapter

from langbot.pkg.api.application.execution import EXECUTION_OPERATIONS
from langbot.pkg.pipeline.process.command_settings import get_bot_command_settings
from langbot.pkg.plugin.handler import _is_host_reserved_query_var
from unit_tests.pipeline.scheduling import enqueue, make_app


async def test_cached_command_settings_keep_query_vars_readable_by_plugins():
    app = make_app()
    runtime = SimpleNamespace(command_settings={'enabled': False, 'prefixes': ['!', '  ']})

    async def get_bot(context, bot_uuid):
        if (context.workspace_uuid, bot_uuid) == ('workspace', 'bot'):
            return SimpleNamespace(bot_entity=runtime)

    app.platform_mgr = SimpleNamespace(get_bot_by_uuid=get_bot)
    query = await enqueue(app)
    enabled, prefixes = await get_bot_command_settings(app, query)
    assert (enabled, prefixes) == (False, ['!'])
    prefixes.clear()
    runtime.command_settings = {'enabled': True, 'prefixes': []}
    assert await get_bot_command_settings(app, query) == (False, ['!'])
    assert await get_bot_command_settings(app, await enqueue(app)) == (True, ['/'])

    output_type = next(item.output_type for item in EXECUTION_OPERATIONS if item.action == 'get_query_vars')
    TypeAdapter(output_type).validate_python({'vars': query.variables}, strict=True)


async def test_offline_bot_uses_saved_command_settings_then_defaults():
    app = make_app()
    saved = {('workspace', 'bot'): {'command_settings': {'enabled': False, 'prefixes': ['#', '']}}}

    async def offline(*args):
        raise RuntimeError('offline')

    async def get_bot(workspace, bot_uuid, *, include_secret):
        return saved[workspace, bot_uuid]

    app.platform_mgr = SimpleNamespace(get_bot_by_uuid=offline)
    app.bot_service = SimpleNamespace(get_bot=get_bot)
    assert await get_bot_command_settings(app, await enqueue(app)) == (False, ['#'])
    saved['workspace', 'bot']['command_settings']['prefixes'] = []
    assert await get_bot_command_settings(app, await enqueue(app)) == (False, ['/'])
    saved.clear()
    assert await get_bot_command_settings(app, await enqueue(app)) == (True, ['/'])
    assert await get_bot_command_settings(app, SimpleNamespace(bot_uuid=None, variables={})) == (True, ['/'])


def test_plugins_cannot_overwrite_cached_command_settings():
    assert _is_host_reserved_query_var('_bot_command_settings')
