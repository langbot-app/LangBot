from __future__ import annotations

from typing import Any, Callable, Coroutine, AsyncGenerator

import pydantic
from pydantic import BaseModel

from langbot_plugin.api.definition.components.base import BaseComponent
from langbot_plugin.api.entities.builtin.command import context
from langbot_plugin.api.entities.builtin.command.context import CommandReturn
from langbot_plugin.api.entities.builtin.command.errors import CommandNotFoundError


class Subcommand(BaseModel):
    """The subcommand model."""

    subcommand: Callable[
        [context.ExecuteContext],
        Coroutine[Any, Any, AsyncGenerator[context.CommandReturn, None]],
    ]
    """The subcommand function."""
    help: str
    """The help message."""
    usage: str
    """The usage message."""
    aliases: list[str]
    """The aliases of the subcommand."""


class Command(BaseComponent):
    """The command component."""

    __kind__ = "Command"

    registered_subcommands: dict[str, Subcommand] = pydantic.Field(default_factory=dict)

    def __init__(self):
        self.registered_subcommands = {}

    def subcommand(
        self,
        name: str,
        help: str = "",
        usage: str = "",
        aliases: list[str] = [],
    ) -> Callable[
        [
            Callable[
                [context.ExecuteContext],
                Coroutine[Any, Any, AsyncGenerator[context.CommandReturn, None]],
            ]
        ],
        Callable[
            [context.ExecuteContext],
            Coroutine[Any, Any, AsyncGenerator[context.CommandReturn, None]],
        ],
    ]:
        """Register a subcommand."""

        def decorator(
            subcommand: Callable[
                [context.ExecuteContext],
                Coroutine[Any, Any, AsyncGenerator[context.CommandReturn, None]],
            ],
        ) -> Callable[
            [context.ExecuteContext],
            Coroutine[Any, Any, AsyncGenerator[context.CommandReturn, None]],
        ]:
            self.registered_subcommands[name] = Subcommand(
                subcommand=subcommand,
                help=help,
                usage=usage,
                aliases=aliases,
            )
            return subcommand

        return decorator

    def _find_subcommand(self, name: str) -> Subcommand | None:
        """Find a subcommand by its registered name, then by its aliases."""
        if name in self.registered_subcommands:
            return self.registered_subcommands[name]
        for registered_name, subcommand in self.registered_subcommands.items():
            # '*' already receives every unmatched word as a parameter.
            if registered_name != "*" and name in subcommand.aliases:
                return subcommand
        return None

    async def _execute(
        self, context: context.ExecuteContext
    ) -> AsyncGenerator[context.CommandReturn, None]:
        """Execute the command."""
        next_crt_command = context.crt_params[0] if len(context.crt_params) > 0 else ""
        matched = self._find_subcommand(next_crt_command)
        if matched is None:
            # find if there is a subcommand with '*' name
            for subcommand in self.registered_subcommands:
                if subcommand == "*":
                    async for return_value in self.registered_subcommands[
                        subcommand
                    ].subcommand(self, context):
                        yield return_value
                        return

            yield CommandReturn(error=CommandNotFoundError(next_crt_command))
            return

        context.shift()

        async for return_value in matched.subcommand(self, context):
            yield return_value
