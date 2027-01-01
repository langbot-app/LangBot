"""Registration contracts for built-in command operators."""

import pytest

from langbot.pkg.command import operator
from langbot.pkg.command.cmdmgr import CommandManager


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    monkeypatch.setattr(operator, 'preregistered_operators', [])


@pytest.mark.asyncio
async def test_registered_tree_exposes_initialized_commands_and_independent_privileges():
    @operator.operator_class(
        name='plugin', alias=['plugins'], help='Manage plugins', usage='plugin <action>', privilege=2
    )
    class Plugin(operator.CommandOperator):
        async def initialize(self):
            self.ready_for = self.ap

        async def execute(self, context):
            yield self.path

    @operator.operator_class(name='list', parent_class=Plugin)
    class ListPlugins(Plugin):
        pass

    @operator.operator_class(name='show', parent_class=ListPlugins)
    class ShowPlugin(Plugin):
        pass

    @operator.operator_class(name='install', parent_class=Plugin, privilege=2)
    class InstallPlugin(Plugin):
        pass

    @operator.operator_class(name='help')
    class Help(Plugin):
        pass

    app = object()
    manager = CommandManager(app)
    await manager.initialize()

    paths = {cmd.path: cmd for cmd in manager.cmd_list}
    assert sorted(cmd.path for cmd in manager.cmd_list) == [
        'help',
        'plugin',
        'plugin.install',
        'plugin.list',
        'plugin.list.show',
    ]
    assert all(cmd.ready_for is app for cmd in manager.cmd_list)
    root = paths['plugin']
    assert (root.alias, root.help, root.usage) == (['plugins'], 'Manage plugins', 'plugin <action>')
    assert root.lowest_privilege == 2
    assert {child.name: child.lowest_privilege for child in root.children} == {'list': 1, 'install': 2}
    assert [child.path for child in paths['plugin.list'].children] == ['plugin.list.show']
    assert not paths['help'].children


def test_invalid_operators_cannot_be_used():
    with pytest.raises(AssertionError):
        operator.operator_class('invalid')(object)

    class MissingExecute(operator.CommandOperator):
        pass

    with pytest.raises(TypeError):
        MissingExecute(object())
