"""Neutral MCP server configuration helpers for Runner integrations."""

from __future__ import annotations

import dataclasses
import typing


@dataclasses.dataclass(frozen=True)
class AgentMCPServerConfig:
    """Neutral MCP server config used by runner plugins.

    Plugins can adapt this model to a client's MCP configuration without
    depending on SDK internals.
    """

    name: str
    transport: str
    url: str = ""
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = dataclasses.field(default_factory=dict)

    @classmethod
    def stdio(
        cls,
        *,
        name: str,
        command: str,
        args: typing.Sequence[str] = (),
        env: dict[str, str] | None = None,
    ) -> "AgentMCPServerConfig":
        return cls(
            name=name,
            transport="stdio",
            command=command,
            args=tuple(str(item) for item in args),
            env={str(key): str(value) for key, value in dict(env or {}).items()},
        )

    @classmethod
    def http(
        cls,
        *,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        transport: str = "http",
    ) -> "AgentMCPServerConfig":
        return cls(
            name=name,
            transport=transport,
            url=url,
            headers={
                str(key): str(value) for key, value in dict(headers or {}).items()
            },
        )

    @classmethod
    def from_dict(cls, data: dict[str, typing.Any]) -> "AgentMCPServerConfig":
        transport = str(data.get("transport") or data.get("type") or "").strip()
        if not transport:
            transport = "http" if data.get("url") else "stdio"
        return cls(
            name=str(data.get("name") or ""),
            transport=transport,
            url=str(data.get("url") or ""),
            headers={
                str(k): str(v) for k, v in dict(data.get("headers") or {}).items()
            },
            command=str(data.get("command") or ""),
            args=tuple(str(item) for item in data.get("args") or ()),
            env={str(k): str(v) for k, v in dict(data.get("env") or {}).items()},
        )

    def to_dict(self, *, include_type: bool = False) -> dict[str, typing.Any]:
        data: dict[str, typing.Any] = {
            "name": self.name,
            "transport": self.transport,
        }
        if include_type:
            data["type"] = self.transport
        if self.url:
            data["url"] = self.url
        if self.headers:
            data["headers"] = dict(self.headers)
        if self.command:
            data["command"] = self.command
        if self.args:
            data["args"] = list(self.args)
        if self.env:
            data["env"] = dict(self.env)
        return data
