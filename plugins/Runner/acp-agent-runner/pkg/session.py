"""ACP session request helpers."""

from __future__ import annotations

import typing

CLAUDE_BUILTIN_TOOLS = [
    "Bash",
    "Read",
    "Edit",
    "Write",
    "Glob",
    "Grep",
    "Agent",
]
CLAUDE_ENV_VARS_TO_UNSET = ("CLAUDE_CODE_COORDINATOR_MODE", "ENABLE_TOOL_SEARCH")


def _key_value_pairs(value: typing.Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(key): str(item) for key, item in value.items()}
    if isinstance(value, list):
        return {
            str(item["name"]): str(item["value"])
            for item in value
            if isinstance(item, dict) and "name" in item and "value" in item
        }
    return {}


def _acp_name_value_pairs(value: typing.Any) -> list[dict[str, str]]:
    """Return ACP ``[{name, value}]`` pairs from a dict or an existing pair list."""
    if isinstance(value, dict):
        return [{"name": str(key), "value": str(item)} for key, item in value.items()]
    if isinstance(value, list):
        return [
            {"name": str(item["name"]), "value": str(item["value"])}
            for item in value
            if isinstance(item, dict) and "name" in item and "value" in item
        ]
    return []


def mcp_server_to_acp(server: typing.Any) -> dict[str, typing.Any]:
    """Serialize an SDK MCP server config as an ACP ``McpServer`` entry.

    ACP requires ``headers`` (HTTP) and ``env`` (stdio) to be arrays of
    ``{name, value}`` even when empty; clients such as OpenCode skip servers
    whose fields do not match. The SDK ``to_dict`` omits empty fields and
    emits dicts, so it must not be sent to ACP directly.
    """
    if server.transport == "http":
        return {
            "name": server.name,
            "type": "http",
            "url": server.url,
            "headers": _acp_name_value_pairs(server.headers),
        }
    if server.transport != "stdio":
        raise ValueError(f"unsupported MCP transport: {server.transport}")
    return {
        "name": server.name,
        "type": "stdio",
        "command": server.command,
        "args": [str(item) for item in server.args],
        "env": _acp_name_value_pairs(server.env),
    }


def _claude_mcp_servers(mcp_servers: list[dict[str, typing.Any]]) -> dict[str, dict[str, typing.Any]]:
    servers: dict[str, dict[str, typing.Any]] = {}
    for server in mcp_servers:
        name = str(server.get("name") or "").strip()
        transport = str(server.get("type") or "stdio").strip()
        if not name:
            continue
        if transport in {"http", "sse"}:
            servers[name] = {
                "type": transport,
                "url": str(server.get("url") or ""),
                "headers": _key_value_pairs(server.get("headers")),
                "alwaysLoad": True,
            }
        elif transport == "stdio":
            servers[name] = {
                "type": "stdio",
                "command": str(server.get("command") or ""),
                "args": [str(item) for item in server.get("args") or []],
                "env": _key_value_pairs(server.get("env")),
                "alwaysLoad": True,
            }
    return servers


def build_session_params(
    *,
    provider: str,
    cwd: str,
    mcp_servers: list[dict[str, typing.Any]],
    session_id: str = "",
) -> dict[str, typing.Any]:
    """Build isolated session parameters for the selected ACP provider."""
    params: dict[str, typing.Any] = {
        "cwd": cwd,
        "mcpServers": mcp_servers,
    }
    if session_id:
        params["sessionId"] = session_id
    if provider == "claude-code":
        # Claude's SDK otherwise defers MCP tools behind ToolSearch, which is not
        # consistently enabled by the ACP adapter. Load explicit run-scoped tools
        # before the first prompt and keep project/user MCP discovery disabled.
        # Agent stays available because some Anthropic-compatible models only
        # execute MCP tools from a subagent. Workflow, TaskStop, and ToolSearch
        # remain unavailable to avoid detached or duplicate work.
        params["mcpServers"] = []
        params["_meta"] = {
            "claudeCode": {
                "options": {
                    "strictMcpConfig": True,
                    "mcpServers": _claude_mcp_servers(mcp_servers),
                    "tools": CLAUDE_BUILTIN_TOOLS,
                }
            }
        }
    return params


THOUGHT_LEVEL_CONFIG_IDS = ("thought_level", "effort", "reasoning_effort", "thinking")


def _config_options(result: typing.Any) -> list[dict[str, typing.Any]] | None:
    if not isinstance(result, dict) or not isinstance(result.get("configOptions"), list):
        return None
    return [item for item in result["configOptions"] if isinstance(item, dict) and item.get("id")]


def _find_config_option(
    options: list[dict[str, typing.Any]], category: str, ids: tuple[str, ...]
) -> dict[str, typing.Any] | None:
    for option in options:
        if option.get("category") == category:
            return option
    for option in options:
        if str(option.get("id")) in ids:
            return option
    return None


def _flat_choices(option: dict[str, typing.Any]) -> list[dict[str, typing.Any]]:
    """Return select choices, flattening ACP option groups."""
    choices: list[dict[str, typing.Any]] = []
    for item in option.get("options") or []:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("options"), list):
            choices.extend(child for child in item["options"] if isinstance(child, dict) and "value" in child)
        elif "value" in item:
            choices.append(item)
    return choices


def _match_choice(choices: list[dict[str, typing.Any]], wanted: str) -> str | None:
    wanted_folded = wanted.casefold()
    for key in ("value", "name"):
        for choice in choices:
            if str(choice.get(key) or "").casefold() == wanted_folded:
                return str(choice["value"])
    return None


async def _set_config_option(
    client: typing.Any,
    session_id: str,
    option: dict[str, typing.Any],
    wanted: str,
    *,
    label: str,
    timeout: float,
) -> list[dict[str, typing.Any]] | None:
    from pkg.acp_client import AcpError

    choices = _flat_choices(option)
    value = _match_choice(choices, wanted)
    if value is None:
        available = ", ".join(str(choice["value"]) for choice in choices) or "none"
        raise AcpError(
            f"ACP runtime does not offer {label} {wanted!r}; available: {available}",
            code="acp.config_invalid",
        )
    if str(option.get("currentValue") or "") == value:
        return None
    result = await client.request(
        "session/set_config_option",
        {"sessionId": session_id, "configId": option["id"], "value": value},
        timeout=timeout,
    )
    return _config_options(result)


async def apply_session_selection(
    client: typing.Any,
    session_result: typing.Any,
    session_id: str,
    *,
    model: str,
    thought_level: str,
    timeout: float,
) -> None:
    """Select the configured model and thought level on an ACP session.

    Uses ACP session config options (categories ``model`` and
    ``thought_level``) and falls back to ``session/set_model`` for runtimes that
    only advertise ``models``. Runtimes accept unknown values silently, so the
    value is validated against the advertised choices first.
    """
    from pkg.acp_client import AcpError

    if not model and not thought_level:
        return
    options = _config_options(session_result)
    if model:
        model_option = _find_config_option(options or [], "model", ("model",))
        if model_option is not None:
            options = (
                await _set_config_option(client, session_id, model_option, model, label="model", timeout=timeout)
                or options
            )
        elif isinstance(session_result, dict) and isinstance(session_result.get("models"), dict):
            models = session_result["models"]
            choices = [
                {"value": item.get("modelId"), "name": item.get("name")}
                for item in models.get("availableModels") or []
                if isinstance(item, dict) and item.get("modelId")
            ]
            value = _match_choice(choices, model)
            if value is None:
                available = ", ".join(str(choice["value"]) for choice in choices) or "none"
                raise AcpError(
                    f"ACP runtime does not offer model {model!r}; available: {available}",
                    code="acp.config_invalid",
                )
            if value != models.get("currentModelId"):
                await client.request("session/set_model", {"sessionId": session_id, "modelId": value}, timeout=timeout)
        else:
            raise AcpError("ACP runtime does not support model selection", code="acp.config_invalid")
    if thought_level:
        # Re-read options after a model change: the thought levels depend on the model.
        level_option = _find_config_option(options or [], "thought_level", THOUGHT_LEVEL_CONFIG_IDS)
        if level_option is None:
            raise AcpError(
                "ACP runtime does not offer a thought level option for this model",
                code="acp.config_invalid",
            )
        await _set_config_option(
            client, session_id, level_option, thought_level, label="thought level", timeout=timeout
        )
