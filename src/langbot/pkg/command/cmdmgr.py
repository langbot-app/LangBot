from __future__ import annotations

import re
import typing
import inspect

from ..api.http.context import ExecutionContext
from ..core import app
from . import operator
from . import processor as command_processor
from ..utils import importutil
import langbot_plugin.api.entities.builtin.provider.session as provider_session
import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
from langbot_plugin.api.entities.builtin.command import context as command_context, errors as command_errors

# 引入所有算子以便注册
from . import operators

importutil.import_modules_in_pkg(operators)

# The command name ends at its first whitespace, a newline or a tab included, as
# the plugin command matcher reads it (str.split). Arguments keep the split on
# single spaces, so "draw  cat" still has an empty argument.
_COMMAND_NAME_END = re.compile(r'\r\n|\s')


def _split_command_text(command_text: str) -> list[str]:
    end = _COMMAND_NAME_END.search(command_text)
    if end is None:
        return [command_text]
    return [command_text[: end.start()], *command_text[end.end() :].split(' ')]


class CommandManager:
    ap: app.Application

    cmd_list: list[operator.CommandOperator]
    """
    Runtime command list, flat storage, each object contains a reference to the corresponding child node
    """

    def __init__(self, ap: app.Application):
        self.ap = ap

    async def initialize(self):
        # 设置各个类的路径
        def set_path(cls: operator.CommandOperator, ancestors: list[str]):
            cls.path = '.'.join(ancestors + [cls.name])
            for op in operator.preregistered_operators:
                if op.parent_class == cls:
                    set_path(op, ancestors + [cls.name])

        for cls in operator.preregistered_operators:
            if cls.parent_class is None:
                set_path(cls, [])

        # 应用命令权限配置
        # for cls in operator.preregistered_operators:
        #     if cls.path in self.ap.instance_config.data['command']['privilege']:
        #         cls.lowest_privilege = self.ap.instance_config.data['command']['privilege'][cls.path]

        # 实例化所有类
        self.cmd_list = [cls(self.ap) for cls in operator.preregistered_operators]

        # 设置所有类的子节点
        for cmd in self.cmd_list:
            cmd.children = [child for child in self.cmd_list if child.parent_class == cmd.__class__]

        # 初始化所有类
        for cmd in self.cmd_list:
            await cmd.initialize()

    async def _execute(
        self,
        context: command_context.ExecuteContext,
        operator_list: list[operator.CommandOperator],
        operator: operator.CommandOperator = None,
        bound_plugins: list[str] | None = None,
        *,
        runner_id: str | None = None,
    ) -> typing.AsyncGenerator[command_context.CommandReturn, None]:
        """执行命令"""

        require_context = getattr(self.ap.plugin_connector, 'require_workspace_context', None)
        if require_context is not None:
            result = require_context(
                ExecutionContext(
                    instance_uuid=context.instance_uuid,
                    workspace_uuid=context.workspace_uuid,
                    placement_generation=context.placement_generation,
                    query_uuid=context.query_uuid,
                )
            )
            if inspect.isawaitable(result):
                await result

        command_list = await self.ap.plugin_connector.list_commands(bound_plugins)

        matches = [cmd for cmd in command_list if cmd.metadata.name == context.command]
        # The Runtime dispatches by name to every bound plugin. A legacy pipeline
        # call without an admitted runner must never reach a scoped handler.
        if runner_id is not None or any(command_processor.command_runner_id(cmd) is not None for cmd in matches):
            matches = [
                cmd
                for cmd in matches
                if command_processor.command_runner_id(cmd) == runner_id
                and runner_id != ''
                and (bound_plugins is None or cmd.owner in bound_plugins)
            ]
            bound_plugins = [cmd.owner for cmd in matches]
        if not matches:
            yield command_context.CommandReturn(error=command_errors.CommandNotFoundError(context.command))
            return
        self._apply_command_config(context, matches[0])
        async for ret in self.ap.plugin_connector.execute_command(context, bound_plugins):
            yield ret

    @staticmethod
    def _apply_command_config(context: command_context.ExecuteContext, command: typing.Any) -> None:
        """Expose schema defaults under instance values; skipped on SDKs without ExecuteContext.config."""
        if 'config' not in type(context).model_fields:
            return
        context.config = command_processor.merge_command_config(
            command_processor.command_config_schema(command),
            getattr(context, 'config', None),
        )

    @staticmethod
    def _command_actor_id(
        launcher_type: typing.Any,
        launcher_id: typing.Any,
        sender_id: typing.Any = None,
    ) -> str | None:
        """Return the person who sent the command, never the group itself.

        Bot admins are people. In a group chat the launcher is the group ID,
        so using it would either deny every personal admin or, if group admins
        were accepted, grant every member the admin's privileges. Prefer the
        sender ID; fall back to the launcher ID only for private chats.
        """

        if sender_id is not None and str(sender_id).strip():
            return str(sender_id).strip()

        launcher_type = getattr(launcher_type, 'value', launcher_type)
        if launcher_type == 'person' and launcher_id is not None and str(launcher_id).strip():
            return str(launcher_id).strip()
        return None

    async def is_admin(
        self,
        workspace_uuid: str | None,
        bot_uuid: str,
        launcher_type: str,
        launcher_id: str,
        sender_id: str | None = None,
    ) -> bool:
        """Check whether the person who sent a command is an admin of the bot."""
        actor_id = self._command_actor_id(launcher_type, launcher_id, sender_id)
        if actor_id is None:
            return False

        import sqlalchemy as _sa
        from ..entity.persistence.bot import BotAdmin as _BotAdmin

        conditions = [
            _BotAdmin.bot_uuid == (bot_uuid or ''),
            _BotAdmin.launcher_type == 'person',
            _BotAdmin.launcher_id == actor_id,
        ]
        if workspace_uuid:
            conditions.append(_BotAdmin.workspace_uuid == workspace_uuid)

        _admins = await self.ap.persistence_mgr.execute_async(_sa.select(_BotAdmin).where(*conditions))
        return _admins.first() is not None

    async def resolve_privilege(self, query: pipeline_query.Query) -> int:
        """Resolve the command privilege for one platform query."""
        is_adm = await self.is_admin(
            getattr(query, 'workspace_uuid', None),
            getattr(query, 'bot_uuid', None) or '',
            getattr(query, 'launcher_type', None),
            getattr(query, 'launcher_id', None),
            getattr(query, 'sender_id', None),
        )
        return 2 if is_adm else 1

    async def build_context(
        self,
        *,
        command_text: str,
        full_command_text: str,
        session: provider_session.Session,
        instance_uuid: str,
        workspace_uuid: str,
        placement_generation: int,
        query_id: str,
        query_uuid: str,
        bot_uuid: str,
        launcher_type: str,
        launcher_id: str,
        sender_id: str | None = None,
        config: dict | None = None,
        is_admin: bool | None = None,
    ) -> command_context.ExecuteContext:
        """Construct command execution context."""
        if is_admin is None:
            is_admin = await self.is_admin(workspace_uuid, bot_uuid, launcher_type, launcher_id, sender_id)
        privilege = 2 if is_admin else 1

        ctx = command_context.ExecuteContext(
            instance_uuid=instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=placement_generation,
            query_id=query_id,
            query_uuid=query_uuid,
            session=session,
            command_text=command_text,
            full_command_text=full_command_text,
            command='',
            crt_command='',
            params=_split_command_text(command_text),
            crt_params=_split_command_text(command_text),
            privilege=privilege,
        )
        if config and 'config' in command_context.ExecuteContext.model_fields:
            ctx.config = dict(config)

        ctx.command = ctx.params[0]
        ctx.shift()
        return ctx

    async def execute_command(
        self,
        context: command_context.ExecuteContext,
        bound_plugins: list[str] | None = None,
        *,
        runner_id: str | None = None,
    ) -> typing.AsyncGenerator[command_context.CommandReturn, None]:
        """Execute a prepared command context."""
        async for ret in self._execute(context, self.cmd_list, bound_plugins=bound_plugins, runner_id=runner_id):
            yield ret

    async def execute(
        self,
        command_text: str,
        full_command_text: str,
        query: pipeline_query.Query,
        session: provider_session.Session,
    ) -> typing.AsyncGenerator[command_context.CommandReturn, None]:
        """执行命令（流水线入口）"""

        bound_plugins = query.variables.get('_pipeline_bound_plugins', None)
        ctx = await self.build_context(
            command_text=command_text,
            full_command_text=full_command_text,
            session=session,
            instance_uuid=query.instance_uuid,
            workspace_uuid=query.workspace_uuid,
            placement_generation=query.placement_generation,
            query_id=query.query_id,
            query_uuid=query.query_uuid,
            bot_uuid=query.bot_uuid or '',
            launcher_type=query.launcher_type.value,
            launcher_id=str(query.launcher_id),
            sender_id=getattr(query, 'sender_id', None),
        )

        async for ret in self.execute_command(ctx, bound_plugins=bound_plugins):
            yield ret
