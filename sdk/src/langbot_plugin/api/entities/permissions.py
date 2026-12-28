"""Installation permissions declared by a Plugin manifest."""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Capability = Literal[
    "langbot.info",
    "bot.read",
    "agent.context",
    "agent.context.query",
    "bot.message.send",
    "bot.platform_api",
    "models.read",
    "models.invoke",
    "storage.plugin",
    "storage.workspace",
    "knowledge.read",
    "knowledge.vector",
    "config.read",
    "plugin_tools",
    "mcp",
    "sandbox",
    "schedule.sandbox",
    "schedule.plugin_tools",
    "plugin.read",
]


ToolName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=128)]
PluginOwner = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
]


def delegated_tool_sources(values: object) -> dict[str, str]:
    """Parse exact installation choices. Invalid or ambiguous lists grant nothing."""
    if not isinstance(values, list) or len(values) > 25:
        return {}
    result: dict[str, str] = {}
    for value in values:
        if not isinstance(value, str):
            return {}
        match = re.fullmatch(
            r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):([A-Za-z0-9_-]+)", value
        )
        if not match:
            return {}
        owner, name = match.groups()
        if (
            len(owner) > 256
            or len(name) > 128
            or result.setdefault(name, owner) != owner
        ):
            return {}
    return result


class AgentContextDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    required_tool: ToolName
    scope: Literal["chat", "schedule", "chat_and_schedule"] = "chat"
    managed_knowledge: bool = False


class PluginPermissions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    workspace_operations: list[str] = Field(default_factory=list)
    capabilities: list[Capability] = Field(default_factory=list)
    agent_context: AgentContextDeclaration | None = None
    scheduled_tools: list[ToolName] | None = Field(default=None, max_length=25)

    # Older LocalAgent manifests and stored grants reference the retired parser.
    # Drop only those names, preserving strict validation of every other entry.
    @field_validator("capabilities", mode="before")
    @classmethod
    def _without_parser_capability(cls, value: object) -> object:
        if isinstance(value, list):
            return [entry for entry in value if entry != "knowledge.parser"]
        return value

    @field_validator("workspace_operations", mode="before")
    @classmethod
    def _without_parser_operations(cls, value: object) -> object:
        if isinstance(value, list):
            return [
                entry
                for entry in value
                if entry not in ("knowledge.parser.list", "knowledge.parser.*")
            ]
        return value
