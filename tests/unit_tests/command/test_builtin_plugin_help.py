from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.command.builtin import _help, execute_builtin


@pytest.mark.asyncio
async def test_help_lists_allowed_plugin_commands_and_hides_duplicates_or_denied_commands():
    manifests = [
        (
            'author/demo',
            'processor',
            SimpleNamespace(metadata=SimpleNamespace(name='echo', description={'en_US': 'Echo'})),
        ),
        (
            'author/demo',
            'processor',
            SimpleNamespace(metadata=SimpleNamespace(name='help', description={'en_US': 'Plugin help'})),
        ),
        (
            'author/demo',
            'processor',
            SimpleNamespace(metadata=SimpleNamespace(name='admin', description={'en_US': 'Admin'})),
        ),
    ]
    bot = SimpleNamespace(_effective_plugin_commands=AsyncMock(return_value=manifests))
    settings = {
        'prefixes': ['!'],
        'processors': ['processor'],
        'plugin_permissions': {'author/demo/admin': 'admins'},
    }

    result = await _help(bot, SimpleNamespace(), settings, is_admin=False)

    assert '!echo — Echo' in result
    assert '!admin' not in result
    assert result.count('!help —') == 1


@pytest.mark.asyncio
async def test_execute_builtin_help_uses_bot_command_settings():
    bot = SimpleNamespace(
        bot_entity=SimpleNamespace(command_settings={'prefixes': ['?'], 'processors': []}),
        _effective_plugin_commands=AsyncMock(return_value=[]),
        execution_context=None,
        ap=None,
    )

    result = await execute_builtin(
        bot,
        SimpleNamespace(_selected_route=None),
        None,
        'help',
        '',
        SimpleNamespace(),
        None,
        False,
    )

    assert '?help —' in result
