"""Native CLI runner helpers for Codex."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime
import functools
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import tomllib
import typing
import uuid
from pathlib import Path

from langbot_plugin.api.agent_tools.coding_relay import (
    AgentRuntimeDaemonClient,
    AgentRuntimeDaemonError,
    agent_runtime_daemon_config_from_plugin_config,
    get_agent_runtime_daemon_hub,
)
from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.agent_tools.mcp_access import AgentRunMCPAccess
from langbot_plugin.api.agent_tools.mcp_config import AgentMCPServerConfig
from langbot_plugin.api.definition.components.runner.runner import Runner
from langbot_plugin.api.entities.builtin.runner import (
    InteractionAction,
    InteractionField,
    InteractionOption,
    InteractionRequest,
    InteractionSubmission,
    RunnerContext,
    RunnerResult,
)

# Older supported SDKs still use the original Codex attachment reader.
try:
    from langbot_plugin.api.agent_tools.local_inputs import deliver_attachments
except ModuleNotFoundError as exc:
    if exc.name != "langbot_plugin.api.agent_tools.local_inputs":
        raise
    from pkg.input_files import deliver_attachments
from langbot_plugin.api.agent_tools.runtime_support import local_workspace, session_guard, terminate_process_group
from langbot_plugin.api.agent_tools.steering import resume_checkpoint, run_with_steering

from pkg import desktop
from pkg.scheduled_input import turn_input

SESSION_STATE_KEY = "external.codex_session_id"
SUPPORTED_LOCATIONS = {"local", "remote-ssh", "daemon"}
DEFAULT_TIMEOUT_SECONDS = 1800.0
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
CODEX_STDIO_LIMIT_BYTES = 16 * 1024 * 1024
# Both the delta and the cumulative snapshot go into a 1 MiB SDK frame.
# Leave room for the envelope even at 12 JSON bytes per Unicode character.
MAX_COALESCED_CHARS = 32 * 1024
logger = logging.getLogger(__name__)

APPROVAL_METHOD_CATEGORIES = {
    "item/commandExecution/requestApproval": "command",
    "execCommandApproval": "command",
    "item/fileChange/requestApproval": "file_change",
    "applyPatchApproval": "file_change",
}
APPROVE_ONCE_ACTION = "approve_once"
REJECT_ACTION = "reject"


ASK_USER_QUESTION_TOOL = {
    "type": "function",
    "name": "ask_user_question",
    "description": (
        "Ask the user one or more questions through the LangBot conversation surface. "
        "Use this when work cannot continue without a user choice, confirmation, or value. "
        "Calling it pauses the current run; the user's answers arrive in a later turn."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short title for the interaction."},
            "description": {"type": "string", "description": "Optional context shown before the questions."},
            "questions": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "question": {"type": "string"},
                        "header": {"type": "string"},
                        "placeholder": {"type": "string"},
                        "required": {"type": "boolean"},
                        "multiple": {"type": "boolean"},
                        "options": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {"type": "string"},
                                    "value": {"type": "string"},
                                    "description": {"type": "string"},
                                },
                                "required": ["label"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["id", "question"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["questions"],
        "additionalProperties": False,
    },
}


_AUTH_ASSIGNMENT_RE = re.compile(r"(?i)(\bAuthorization\b[\"']?\s*[:=]\s*[\"']?)(?:Bearer\s+)?[^\"'\s,}\]]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(\b(?:run[_-]?token|mcp[_-]?token|langbot_agent_mcp_token|"
    r"langbot[_-]?asset[_-]?run[_-]?token|api[_-]?key|secret|password)\b"
    r"[\"']?\s*[:=]\s*[\"']?)[^\"'\s,}\]]+"
)


def _redact_secrets(text: str) -> str:
    redacted = _AUTH_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}[REDACTED]", str(text))
    redacted = _BEARER_RE.sub("Bearer [REDACTED]", redacted)
    return _SECRET_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}[REDACTED]", redacted)


class NativeCliError(Exception):
    def __init__(self, message: str, *, code: str = "codex.error", retryable: bool = False) -> None:
        redacted_message = _redact_secrets(message)
        super().__init__(redacted_message)
        self.message = redacted_message
        self.code = code
        self.retryable = retryable


def _to_bool(value: typing.Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _to_float(value: typing.Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value: typing.Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_args(value: typing.Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    text = str(value).strip()
    if not text:
        return []
    if os.name != "nt":
        return shlex.split(text)
    return [
        part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"' else part for part in shlex.split(text, posix=False)
    ]


def _parse_json_object(value: typing.Any, *, label: str) -> dict[str, typing.Any]:
    if value in (None, ""):
        return {}
    if isinstance(value, dict):
        return dict(value)
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError as exc:
        raise NativeCliError(f"{label} must be a JSON object", code="codex.config_invalid") from exc
    if not isinstance(parsed, dict):
        raise NativeCliError(f"{label} must be a JSON object", code="codex.config_invalid")
    return parsed


def _parse_json_list(value: typing.Any, *, label: str) -> list[typing.Any]:
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return list(value)
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError as exc:
        raise NativeCliError(f"{label} must be a JSON array", code="codex.config_invalid") from exc
    if not isinstance(parsed, list):
        raise NativeCliError(f"{label} must be a JSON array", code="codex.config_invalid")
    return parsed


def _parse_config_args(value: typing.Any) -> list[str]:
    if isinstance(value, str) and value.strip().startswith("["):
        return [str(item) for item in _parse_json_list(value, label="args-json")]
    if isinstance(value, list):
        return [str(item) for item in value]
    return _parse_args(value)


def _resolve_local_codex_argv(argv: list[str], env: dict[str, str]) -> list[str]:
    """Resolve bare `codex` to the npm CLI before Windows finds an unrelated exe."""
    if os.name != "nt" or not argv or argv[0].lower() != "codex":
        return argv
    search_path = env.get("PATH") or os.environ.get("PATH")
    npm_shim = shutil.which("codex.cmd", path=search_path)
    if not npm_shim:
        return argv
    codex_js = Path(npm_shim).parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    node = shutil.which("node.exe", path=search_path) or shutil.which("node", path=search_path)
    if not codex_js.is_file() or not node:
        return argv
    return [node, str(codex_js), *argv[1:]]


def _mcp_server_to_config(server: AgentMCPServerConfig) -> dict[str, typing.Any]:
    if server.transport == "http":
        config: dict[str, typing.Any] = {"url": server.url}
        if server.headers:
            config["http_headers"] = dict(server.headers)
        return config
    return {
        "command": server.command,
        "args": list(server.args),
        "env": dict(server.env),
    }


def _mcp_servers_config(servers: list[AgentMCPServerConfig], extra_servers: list[typing.Any]) -> dict[str, typing.Any]:
    mcp_servers: dict[str, typing.Any] = {}
    for server in servers:
        mcp_servers[server.name] = _mcp_server_to_config(server)
    for item in extra_servers:
        if isinstance(item, dict) and item.get("name"):
            server_name = str(item["name"])
            server_config = dict(item)
            server_config.pop("name", None)
            mcp_servers[server_name] = server_config
    return mcp_servers


_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MANAGED_MCP_BEGIN = "# BEGIN langbot-managed mcp_servers (do not edit; regenerated by codex-agent)"
_MANAGED_MCP_END = "# END langbot-managed mcp_servers"


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_key(value: str) -> str:
    return value if _BARE_TOML_KEY_RE.match(value) else _toml_string(value)


def _toml_value(value: typing.Any) -> str:
    if value is None:
        raise NativeCliError("mcp server config cannot contain null values", code="codex.config_invalid")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        parts = [f"{_toml_key(str(key))} = {_toml_value(value[key])}" for key in sorted(value)]
        return "{ " + ", ".join(parts) + " }"
    raise NativeCliError(f"unsupported mcp config value type: {type(value).__name__}", code="codex.config_invalid")


def _mcp_config_toml(mcp_servers: dict[str, typing.Any]) -> str:
    if not mcp_servers:
        return ""
    lines = [_MANAGED_MCP_BEGIN]
    for index, name in enumerate(sorted(mcp_servers)):
        if index:
            lines.append("")
        if not _BARE_TOML_KEY_RE.match(name):
            raise NativeCliError(
                f"mcp server name {name!r} must contain only ASCII letters, digits, '_' or '-'",
                code="codex.config_invalid",
            )
        server = mcp_servers[name]
        if not isinstance(server, dict):
            raise NativeCliError(f"mcp server {name!r} must be a JSON object", code="codex.config_invalid")
        lines.append(f"[mcp_servers.{name}]")
        for key in sorted(server):
            lines.append(f"{_toml_key(str(key))} = {_toml_value(server[key])}")
    lines.append(_MANAGED_MCP_END)
    return "\n".join(lines) + "\n"


def _safe_home_name(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip(".-")
    return safe[:96] or f"run-{uuid.uuid4()}"


def _per_run_home_name(home_key: str) -> str:
    return f"{_safe_home_name(home_key)}-{uuid.uuid4().hex[:12]}"


def _shared_codex_home(env: dict[str, str]) -> Path:
    configured = env.get("CODEX_HOME") or os.environ.get("CODEX_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".codex"


def _pending_session_tool_calls(shared_home: Path, session_id: str) -> set[str]:
    """Return tool call ids that have no matching output in a persisted session."""
    sessions_dir = shared_home / "sessions"
    if not session_id or not sessions_dir.is_dir():
        return set()

    call_ids: set[str] = set()
    output_ids: set[str] = set()
    try:
        rollout_paths = sessions_dir.rglob(f"rollout-*-{session_id}.jsonl")
        for rollout_path in rollout_paths:
            with rollout_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    payload = record.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    item_type = str(payload.get("type") or "")
                    call_id = str(payload.get("call_id") or "").strip()
                    if not call_id:
                        continue
                    if item_type in {"custom_tool_call", "function_call"}:
                        call_ids.add(call_id)
                    elif item_type in {"custom_tool_call_output", "function_call_output"}:
                        output_ids.add(call_id)
    except OSError as exc:
        logger.warning("Could not inspect Codex session %s: %s", session_id, exc)
        return set()
    return call_ids - output_ids


def _symlink_or_copy_file(src: Path, dst: Path) -> None:
    if not src.exists():
        return
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        dst.symlink_to(src)
    except OSError:
        shutil.copy2(src, dst)


def _symlink_or_copy_dir(src: Path, dst: Path) -> None:
    if not src.exists() or not src.is_dir():
        return
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink():
            dst.unlink()
        return
    try:
        dst.symlink_to(src, target_is_directory=True)
    except OSError:
        shutil.copytree(src, dst, dirs_exist_ok=True)


def _local_output_config(base: str, managed: str, workspace: Path) -> str:
    """Set the single tool's default only on the Runner's own run-scoped MCP transport."""
    settings = tomllib.loads(base)
    generated = tomllib.loads(managed)["mcp_servers"]
    configured = settings.get("mcp_servers", {})
    server = generated["langbot_agent"]
    override = configured.get("langbot_agent", {})
    # Project settings can replace the server or select a different tool policy.
    inherited = False
    for parent in (workspace, *workspace.parents):
        path = parent / ".codex" / "config.toml"
        if not path.is_file():
            continue
        project = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {}).get("langbot_agent")
        if project is not None:
            inherited = True
            if "command" in project or "url" in project:
                generated.pop("langbot_agent", None)
                break
    if (
        not inherited
        and not settings.get("profile")
        and not any(
            key in override
            for key in ("command", "url", "enabled", "disabled_tools", "enabled_tools", "default_tools_approval_mode")
        )
        and "deliver_output_file" not in override.get("tools", {})
    ):
        server["tools"] = {**override.get("tools", {}), "deliver_output_file": {"approval_mode": "approve"}}
    if not (configured.keys() & generated.keys()):
        return base + "\n" + _mcp_config_toml(generated)
    # Merge operator policy in the ephemeral copy. An operator-managed endpoint
    # keeps its own transport and never receives the generated run credentials.
    for name in configured.keys() & generated.keys():
        existing = configured[name]
        if "command" in existing or "url" in existing:
            generated[name] = existing
        else:
            merged = {**generated[name], **existing}
            if "tools" in generated[name]:
                merged["tools"] = {**existing.get("tools", {}), **generated[name]["tools"]}
            generated[name] = merged
    settings["mcp_servers"] = {**configured, **generated}
    return "\n".join(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in settings.items()) + "\n"


def _prepare_local_codex_home(
    workspace: str,
    home_key: str,
    env: dict[str, str],
    mcp_toml: str,
    *,
    local_output_tool: bool = False,
) -> tuple[dict[str, str], str]:
    workspace_path = Path(workspace).expanduser().resolve()
    workspace_path.mkdir(parents=True, exist_ok=True)
    home_parent = workspace_path / ".langbot-codex-home"
    home_parent.mkdir(parents=True, exist_ok=True)
    home = home_parent / _per_run_home_name(home_key)
    home.mkdir(mode=0o700)
    home.chmod(0o700)

    shared = _shared_codex_home(env)
    _symlink_or_copy_file(shared / "auth.json", home / "auth.json")
    shared_sessions = shared / "sessions"
    shared_sessions.mkdir(parents=True, exist_ok=True)
    _symlink_or_copy_dir(shared_sessions, home / "sessions")
    for name in ("config.json", "config.toml", "instructions.md"):
        src = shared / name
        if src.exists():
            shutil.copy2(src, home / name)
    config_path = home / "config.toml"
    if not config_path.exists():
        config_path.write_text("", encoding="utf-8")
    if mcp_toml:
        if local_output_tool:
            config_path.write_text(
                _local_output_config(config_path.read_text(encoding="utf-8"), mcp_toml, workspace_path),
                encoding="utf-8",
            )
        else:
            with config_path.open("a", encoding="utf-8") as handle:
                handle.write("\n")
                handle.write(mcp_toml)
        config_path.chmod(0o600)

    updated_env = dict(env)
    updated_env["CODEX_HOME"] = str(home)
    return updated_env, str(workspace_path)


def _remote_mcp_stdin_prelude(mcp_toml: str) -> bytes:
    if not mcp_toml:
        return b""
    return base64.b64encode(("\n" + mcp_toml).encode("utf-8")) + b"\n"


def _remote_codex_home_lines(home_key: str, *, read_mcp_from_stdin: bool) -> list[str]:
    run_home = f".langbot-codex-home/{_per_run_home_name(home_key)}"
    lines = [
        f"run_home={shlex.quote(run_home)}",
        'shared_home="${CODEX_HOME:-$HOME/.codex}"',
        'mkdir -p "$run_home"',
        '[ -f "$shared_home/auth.json" ] && { ln -s "$shared_home/auth.json" "$run_home/auth.json" 2>/dev/null || cp "$shared_home/auth.json" "$run_home/auth.json"; } || :',
        'mkdir -p "$shared_home/sessions"',
        'ln -s "$shared_home/sessions" "$run_home/sessions" 2>/dev/null || cp -R "$shared_home/sessions" "$run_home/sessions"',
        '[ -f "$shared_home/config.json" ] && cp "$shared_home/config.json" "$run_home/config.json" || :',
        '[ -f "$shared_home/config.toml" ] && cp "$shared_home/config.toml" "$run_home/config.toml" || :',
        '[ -f "$shared_home/instructions.md" ] && cp "$shared_home/instructions.md" "$run_home/instructions.md" || :',
        'touch "$run_home/config.toml"',
    ]
    if read_mcp_from_stdin:
        lines.append('IFS= read -r langbot_mcp_config_b64 || langbot_mcp_config_b64=""')
        lines.append(
            '[ -n "$langbot_mcp_config_b64" ] && printf %s "$langbot_mcp_config_b64" | base64 -d >> "$run_home/config.toml" || :'
        )
        lines.append('chmod 600 "$run_home/config.toml"')
    lines.append('export CODEX_HOME="$PWD/$run_home"')
    return lines


def _remote_shell_command(
    workspace: str,
    argv: list[str],
    env: dict[str, str],
    *,
    home_key: str,
    read_mcp_from_stdin: bool = False,
) -> str:
    lines = ["set -e"]
    lines.extend(f"export {shlex.quote(key)}={shlex.quote(value)}" for key, value in env.items())
    if workspace:
        quoted_workspace = shlex.quote(workspace)
        lines.append(f"mkdir -p {quoted_workspace}")
        lines.append(f"cd {quoted_workspace}")
    lines.extend(_remote_codex_home_lines(home_key, read_mcp_from_stdin=read_mcp_from_stdin))
    lines.append(f"exec {shlex.join(argv)}")
    return f"bash -lc {shlex.quote(chr(10).join(lines))}"


def _input_text(ctx: RunnerContext) -> str:
    return turn_input(ctx, ctx.input.to_text().strip())


def _interaction_from_questions(
    *,
    interaction_id: str,
    title: str,
    description: str,
    questions: typing.Any,
) -> tuple[InteractionRequest, dict[str, typing.Any]]:
    if not isinstance(questions, list) or not questions:
        raise NativeCliError("ask_user_question requires at least one question", code="codex.interaction_invalid")

    fields: list[InteractionField] = []
    continuation_questions: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for index, raw_question in enumerate(questions[:20], start=1):
        question = raw_question if isinstance(raw_question, dict) else {}
        field_id = str(question.get("id") or f"question_{index}").strip()[:128]
        if not field_id or field_id in seen_ids:
            field_id = f"question_{index}"
        seen_ids.add(field_id)
        label = str(question.get("question") or question.get("header") or f"Question {index}").strip()[:512]
        raw_options = question.get("options")
        options: list[InteractionOption] = []
        if isinstance(raw_options, list):
            for option_index, raw_option in enumerate(raw_options[:100], start=1):
                option = raw_option if isinstance(raw_option, dict) else {"label": raw_option}
                option_label = str(option.get("label") or option.get("value") or f"Option {option_index}").strip()
                option_value = str(option.get("value") or option_label).strip()
                if not option_label or not option_value:
                    continue
                options.append(
                    InteractionOption(
                        value=option_value[:512],
                        label=option_label[:512],
                        description=(str(option["description"])[:2000] if option.get("description") else None),
                    )
                )
        multiple = bool(question.get("multiple") or question.get("multiSelect"))
        field_type = "multiselect" if options and multiple else "select" if options else "text"
        fields.append(
            InteractionField(
                id=field_id,
                label=label,
                type=field_type,
                required=bool(question.get("required", True)),
                options=options,
                placeholder=(str(question["placeholder"])[:1000] if question.get("placeholder") else None),
            )
        )
        continuation_questions.append({"id": field_id, "question": label})

    request_title = (title or "User input required").strip()[:1000]
    request = InteractionRequest(
        interaction_id=interaction_id[:255],
        kind="form",
        title=request_title,
        description=description.strip()[:10000] or None,
        fields=fields,
        actions=[],
        fallback_text=f"{request_title}: " + "; ".join(field.label for field in fields),
    )
    continuation = {
        "version": 1,
        "kind": "question",
        "interaction_id": request.interaction_id,
        "questions": continuation_questions,
    }
    return request, continuation


def _interaction_from_codex_request(
    method: str,
    params: dict[str, typing.Any],
) -> tuple[InteractionRequest, dict[str, typing.Any]]:
    if method == "item/tool/call":
        arguments = params.get("arguments")
        data = arguments if isinstance(arguments, dict) else {}
        correlation_id = str(params.get("callId") or uuid.uuid4().hex)
        title = str(data.get("title") or "User input required")
        description = str(data.get("description") or "")
        questions = data.get("questions")
    else:
        correlation_id = str(params.get("itemId") or uuid.uuid4().hex)
        title = "User input required"
        description = ""
        questions = params.get("questions")
    request, continuation = _interaction_from_questions(
        interaction_id=f"codex-{correlation_id}",
        title=title,
        description=description,
        questions=questions,
    )
    continuation.update(
        {
            "provider_method": method,
            "provider_call_id": correlation_id,
            "thread_id": str(params.get("threadId") or ""),
            "turn_id": str(params.get("turnId") or ""),
        }
    )
    return request, continuation


def _approval_item(params: dict[str, typing.Any], items: dict[str, dict[str, typing.Any]]) -> dict[str, typing.Any]:
    item_id = str(params.get("itemId") or params.get("callId") or "")
    item = items.get(item_id)
    return dict(item) if isinstance(item, dict) else {}


def _approval_evidence(
    method: str,
    params: dict[str, typing.Any],
    item: dict[str, typing.Any],
) -> tuple[str, dict[str, typing.Any]]:
    category = APPROVAL_METHOD_CATEGORIES.get(method, "")
    if category == "command":
        command = params.get("command")
        if command in (None, ""):
            command = item.get("command")
        cwd = params.get("cwd")
        if cwd in (None, ""):
            cwd = item.get("cwd")
        evidence = {
            "command": command,
            "cwd": cwd,
            "additional_permissions": params.get("additionalPermissions"),
            "network_approval_context": params.get("networkApprovalContext"),
        }
    elif category == "file_change":
        changes = params.get("fileChanges")
        if changes in (None, ""):
            changes = item.get("changes")
        evidence = {
            "changes": changes,
            "grant_root": params.get("grantRoot"),
        }
    else:
        raise NativeCliError(f"unsupported Codex approval method: {method}", code="codex.approval_invalid")
    return category, evidence


def _approval_fingerprint(category: str, evidence: dict[str, typing.Any]) -> str:
    canonical = json.dumps(
        {"category": category, "evidence": evidence},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _approval_summary(category: str, params: dict[str, typing.Any], evidence: dict[str, typing.Any]) -> str:
    reason = _redact_secrets(str(params.get("reason") or "").strip())
    lines: list[str] = []
    if reason:
        lines.append(f"Reason / 原因: {reason}")
    if category == "command":
        command = evidence.get("command")
        if isinstance(command, list):
            command_text = " ".join(str(part) for part in command)
        else:
            command_text = str(command or "")
        if command_text:
            lines.append(f"Command / 命令:\n{_redact_secrets(command_text)}")
        if evidence.get("cwd"):
            lines.append(f"Working directory / 工作目录: {evidence['cwd']}")
    else:
        changes = evidence.get("changes")
        paths: list[str] = []
        if isinstance(changes, dict):
            paths = [str(path) for path in changes][:20]
        elif isinstance(changes, list):
            for change in changes[:20]:
                if isinstance(change, dict):
                    path = change.get("path") or change.get("filePath")
                    if path:
                        paths.append(str(path))
        if paths:
            lines.append("Files / 文件:\n" + "\n".join(f"- {path}" for path in paths))
        if evidence.get("grant_root"):
            lines.append(f"Write root / 写入目录: {evidence['grant_root']}")
    if not lines:
        lines.append("Codex requested permission to continue this operation. / Codex 请求授权以继续此操作。")
    return "\n\n".join(lines)[:10000]


def _interaction_from_codex_approval(
    method: str,
    params: dict[str, typing.Any],
    item: dict[str, typing.Any],
) -> tuple[InteractionRequest, dict[str, typing.Any]]:
    category, evidence = _approval_evidence(method, params, item)
    fingerprint = _approval_fingerprint(category, evidence)
    summary = _approval_summary(category, params, evidence)
    correlation_id = str(params.get("approvalId") or params.get("itemId") or params.get("callId") or uuid.uuid4().hex)
    title = (
        "Codex command approval / Codex 命令审批"
        if category == "command"
        else "Codex file change approval / Codex 文件修改审批"
    )
    request = InteractionRequest(
        interaction_id=f"codex-approval-{correlation_id}"[:255],
        kind="confirmation",
        title=title,
        description=summary,
        actions=[
            InteractionAction(id=APPROVE_ONCE_ACTION, label="Approve once / 批准一次", style="primary"),
            InteractionAction(id=REJECT_ACTION, label="Reject / 拒绝", style="danger"),
        ],
        fallback_text=f"{title}\n\n{summary}\n\nReply 1 to approve once or 2 to reject. / 回复 1 批准一次，或回复 2 拒绝。",
    )
    continuation = {
        "version": 1,
        "kind": "approval",
        "interaction_id": request.interaction_id,
        "provider_method": method,
        "thread_id": str(params.get("threadId") or params.get("conversationId") or ""),
        "turn_id": str(params.get("turnId") or ""),
        "approval_category": category,
        "approval_fingerprint": fingerprint,
        "approval_summary": summary,
    }
    return request, continuation


class NativeCodexRunner(Runner):
    def _validate_config(self, ctx: RunnerContext) -> dict[str, typing.Any]:
        data = ctx.config or {}
        location = str(data.get("location", "local") or "local").strip()
        if location not in SUPPORTED_LOCATIONS:
            raise NativeCliError("location must be local, remote-ssh, or daemon", code="codex.config_invalid")
        workspace = str(data.get("workspace") or "").strip()
        workspace = local_workspace(workspace) if location == "local" else workspace or os.getcwd()
        ssh_target = str(data.get("ssh-target") or data.get("ssh_target") or "").strip()
        if location == "remote-ssh" and not ssh_target:
            raise NativeCliError("ssh-target is required when location=remote-ssh", code="codex.config_invalid")
        daemon_id = str(data.get("daemon-id") or data.get("daemon_id") or "").strip()
        if location == "daemon" and not daemon_id:
            raise NativeCliError("daemon-id is required when location=daemon", code="codex.config_invalid")
        if location == "daemon" and os.environ.get("LANGBOT_PLUGIN_RUNTIME_PROFILE") == "shared":
            raise NativeCliError("daemon mode is unavailable in shared runtime", code="codex.config_invalid")
        approval_policy = str(data.get("approval-policy", "never") or "never").strip()
        if approval_policy not in {"inherit", "untrusted", "on-request", "never"}:
            raise NativeCliError(
                "approval-policy must be inherit, untrusted, on-request, or never",
                code="codex.config_invalid",
            )
        sandbox_mode = str(data.get("sandbox-mode", "danger-full-access") or "danger-full-access").strip()
        if sandbox_mode not in {"inherit", "read-only", "workspace-write", "danger-full-access"}:
            raise NativeCliError(
                "sandbox-mode must be inherit, read-only, workspace-write, or danger-full-access",
                code="codex.config_invalid",
            )
        reasoning_effort = str(data.get("reasoning-effort", "inherit") or "inherit").strip()
        if reasoning_effort not in {"inherit", *REASONING_EFFORTS}:
            raise NativeCliError(
                f"reasoning-effort must be inherit or one of: {', '.join(REASONING_EFFORTS)}",
                code="codex.config_invalid",
            )
        return {
            "location": location,
            "workspace": workspace,
            "model": str(data.get("model") or "").strip(),
            "reasoning_effort": "" if reasoning_effort == "inherit" else reasoning_effort,
            "command": str(data.get("command") or "codex"),
            "args": _parse_config_args(data.get("args-json") or data.get("args")),
            "env": {str(k): str(v) for k, v in _parse_json_object(data.get("env-json"), label="env-json").items()},
            "ssh_target": ssh_target,
            "ssh_port": _to_int(data.get("ssh-port"), 22),
            "daemon_id": daemon_id,
            "daemon_connect_timeout": _to_float(data.get("daemon-connect-timeout"), 30.0),
            "timeout": _to_float(data.get("timeout"), DEFAULT_TIMEOUT_SECONDS),
            "streaming": _to_bool(data.get("streaming"), True),
            "session_prompt": str(data.get("session-prompt") or "").strip(),
            "reuse_session": _to_bool(data.get("reuse-session"), True),
            "desktop_owners": _parse_json_object(data.get("desktop-owners-json"), label="desktop-owners-json"),
            "desktop_queue": _to_bool(data.get("desktop-queue"), False),
            "approval_policy": None if approval_policy == "inherit" else approval_policy,
            "sandbox_mode": None if sandbox_mode == "inherit" else sandbox_mode,
            "langbot_assets_enabled": _to_bool(data.get("langbot-assets-enabled"), True),
            "local_output_files": data.get("local-output-files-enabled", True) is True,
            "mcp_bridge_transport": str(data.get("mcp-bridge-transport", "auto") or "auto").strip(),
            "mcp_servers": _parse_json_list(data.get("mcp-servers-json"), label="mcp-servers-json"),
            "daemon_hub": agent_runtime_daemon_config_from_plugin_config(
                self.get_plugin_config(),
                env_prefix="LANGBOT_CODEX_DAEMON",
                default_port=8768,
            ),
        }

    def _stored_session_id(self, ctx: RunnerContext) -> str:
        checkpoint = resume_checkpoint(ctx, SESSION_STATE_KEY)
        if checkpoint is not None:
            return checkpoint
        return str(ctx.state.conversation.get(SESSION_STATE_KEY) or "").strip()

    def _resume_session_id(self, ctx: RunnerContext, config: dict[str, typing.Any]) -> str:
        stored = self._stored_session_id(ctx)
        recovering = ctx.runtime.metadata.get("recovery", {}).get("mode") == "resume"
        if not stored or (not config["reuse_session"] and not recovering):
            return ""
        if config["location"] == "local":
            env = {**os.environ, **config["env"]}
            pending_calls = _pending_session_tool_calls(_shared_codex_home(env), stored)
            if pending_calls:
                if recovering or config.get("desktop_owners"):
                    raise NativeCliError(
                        "Source session has tool calls without output; inspect their effects",
                        code="codex.resume_unsafe",
                    )
                logger.warning(
                    "Starting a new Codex session because %s has %d tool call(s) without output",
                    stored,
                    len(pending_calls),
                )
                return ""
        if stored:
            return stored
        return ""

    def _argv(self, config: dict[str, typing.Any]) -> list[str]:
        return [*_parse_args(config["command"]), "app-server", "--listen", "stdio://", *config["args"]]

    def _mcp_access(self, ctx: RunnerContext, config: dict[str, typing.Any]) -> AgentRunMCPAccess | None:
        if not config["langbot_assets_enabled"]:
            return None
        api = self.get_run_api(ctx)
        tools = {}
        if outputs := config.get("_local_outputs"):
            from langbot_plugin.api.agent_tools.local_outputs import LocalOutputTools

            tools["tools"] = LocalOutputTools(api, ctx, outputs)
        access = AgentRunMCPAccess(
            api,
            ctx,
            enabled=True,
            location=config["location"],
            mode="ephemeral",
            transport=config["mcp_bridge_transport"],
            bridge_request_timeout=config["timeout"],
            **tools,
        )
        access.start()
        return access

    async def manage_session(self, ctx, request):
        """The SDK dispatches this separately from ordinary prompts."""
        config = self._validate_config(ctx)
        desktop.authorize(
            ctx, config["desktop_owners"], config, os.getenv("LANGBOT_PLUGIN_RUNTIME_PROFILE") == "shared"
        )
        if ctx.input.attachments or ctx.runtime.metadata.get("recovery"):
            raise desktop.DesktopError("Send commands as a separate text message.")
        command = (request.operation, request.argument)
        if command[0] not in desktop.COMMANDS and command[0] != "describe":
            raise desktop.DesktopError("Unknown desktop command.")
        changes = {}
        text = ""
        async with contextlib.aclosing(self._desktop_events(ctx, config, command, "")) as events:
            async for result in events:
                if result.type == "state.updated":
                    changes[result.data["key"]] = result.data["value"]
                elif result.type == "message.completed":
                    text = result.data["message"]["content"]
                elif result.type == "run.completed":
                    return {"text": text, "changes": changes, "settings": result.data.get("settings", {})}
        raise desktop.DesktopError("Session command did not complete.")

    async def _reject_pending(self, ctx, terminal):
        """Older hosts can still enqueue steering during a desktop turn. Never replay it."""
        caps = getattr(getattr(ctx, "context", None), "available_apis", None)
        if not getattr(caps, "steering_pull", False):
            return
        api = self.get_run_api(ctx)
        claim = getattr(caps, "steering_ack", False) is True
        for _ in range(100):
            batch = (
                await api.steering_pull(mode="all", limit=1, claim=True)
                if claim
                else await api.steering_pull(mode="all")
            )
            if not batch.items:
                break
            for item in batch.items:
                sequence = terminal.sequence or 1
                yield RunnerResult(
                    type="message.completed",
                    run_id=ctx.run_id,
                    sequence=sequence,
                    data={"message": {"role": "assistant", "content": desktop.REJECTED}},
                )
                terminal.sequence = sequence + 1
                if claim:
                    if not item.delivery_id:
                        raise desktop.DesktopError("Missing follow-up delivery ID.")
                    ack = await api.steering_ack([item.delivery_id])
                    if item.delivery_id not in ack.acknowledged:
                        raise desktop.DesktopError("Follow-up rejection was not acknowledged.")

    async def _desktop_events(self, ctx, config, command, prompt):
        env = {**os.environ, **config["env"]}
        home = _shared_codex_home(env).resolve()
        if not home.is_dir():
            raise desktop.DesktopError("Local Codex home unavailable.")
        env["CODEX_HOME"] = str(home)
        argv = _resolve_local_codex_argv(self._argv(config), env)
        sid = self._stored_session_id(ctx) if command else self._resume_session_id(ctx, config)
        async with contextlib.aclosing(
            _run_cli_process(
                ctx,
                argv[0],
                argv[1:],
                cwd=config["workspace"],
                env=env,
                timeout=config["timeout"],
                streaming=config["streaming"],
                resume_session_id=sid,
                prompt=prompt,
                agent_cwd=config["workspace"],
                session_prompt=config["session_prompt"],
                desktop_home=home,
                desktop_command=command,
                desktop_queue=config["desktop_queue"],
            )
        ) as events:
            async for result in events:
                yield result

    async def run(self, ctx: RunnerContext) -> typing.AsyncGenerator[RunnerResult, None]:
        cleanup = contextlib.AsyncExitStack()
        outputs = None
        try:
            config = self._validate_config(ctx)
            if getattr(ctx, "session_control", None) is not None:
                raise desktop.DesktopError("Session controls require a compatible plugin SDK.")
            prompt = _input_text(ctx)
            if config["desktop_owners"]:
                desktop.authorize(
                    ctx, config["desktop_owners"], config, os.getenv("LANGBOT_PLUGIN_RUNTIME_PROFILE") == "shared"
                )
                command = desktop.parse(prompt)
                if command and ctx.runtime.metadata.get("managed_session"):
                    raise desktop.DesktopError("Use the enabled session commands shown in /help.")
                if command and (ctx.input.attachments or ctx.runtime.metadata.get("recovery")):
                    raise desktop.DesktopError("Send commands as a separate text message.")
                if not command:
                    attachments = await deliver_attachments(ctx, lambda: self.get_run_api(ctx), config)
                    prompt = "\n\n".join(part for part in (prompt, attachments) if part)
                    if not prompt:
                        raise NativeCliError("input text is required", code="codex.empty_input")
                async with contextlib.aclosing(self._desktop_events(ctx, config, command, prompt)) as events:
                    async for result in events:
                        if result.type in ("run.completed", "run.failed"):
                            async for notice in self._reject_pending(ctx, result):
                                yield notice
                        yield result
                return
            attachments = await deliver_attachments(ctx, lambda: self.get_run_api(ctx), config)
            prompt = "\n\n".join(part for part in (prompt, attachments) if part)
            if not prompt:
                raise NativeCliError("input text is required", code="codex.empty_input")

            caps = getattr(getattr(ctx, "context", None), "available_apis", None)
            if (
                config["location"] == "local"
                and config["local_output_files"]
                and config["langbot_assets_enabled"]
                and not any(
                    isinstance(item, dict) and item.get("name") == "langbot_agent" for item in config["mcp_servers"]
                )
                and getattr(caps, "run_outputs", False)
            ):
                try:
                    from langbot_plugin.api.agent_tools.local_outputs import LocalOutputs
                except ModuleNotFoundError as exc:
                    if exc.name != "langbot_plugin.api.agent_tools.local_outputs":
                        raise
                else:
                    outputs = await cleanup.enter_async_context(LocalOutputs.for_run(ctx, config["workspace"]))
                    if outputs is not None:
                        config["_local_outputs"] = outputs

            def run_turn(turn_prompt: str, resume_session_id: str) -> typing.AsyncGenerator[RunnerResult, None]:
                if config["location"] == "daemon":
                    return self._run_daemon(ctx, config, turn_prompt, resume_session_id)
                if outputs is not None:
                    turn_prompt += "\n\n" + outputs.instructions()
                return self._run_local_or_ssh(ctx, config, turn_prompt, resume_session_id)

            events = run_with_steering(
                ctx,
                lambda: self.get_run_api(ctx),
                run_turn,
                initial_prompt=prompt,
                initial_resume_session_id=self._resume_session_id(ctx, config),
                session_state_key=SESSION_STATE_KEY,
                attachment_notice=(
                    "[The attachments of this follow-up message were not received. "
                    "Ask the user to send them again after this task finishes; do not guess their content.]"
                ),
            )
            async with contextlib.aclosing(events):
                outgoing = outputs.finish(ctx, events, error_prefix="codex") if outputs is not None else events
                async with contextlib.aclosing(outgoing):
                    async for result in outgoing:
                        yield result
        except desktop.DesktopError as exc:
            yield RunnerResult.run_failed(ctx.run_id, error=str(exc), code="codex.desktop")
        except NativeCliError as exc:
            yield RunnerResult.run_failed(ctx.run_id, error=exc.message, code=exc.code, retryable=exc.retryable)
        except AgentRuntimeDaemonError as exc:
            yield RunnerResult.run_failed(ctx.run_id, error=exc.message, code=exc.code, retryable=exc.retryable)
        finally:
            await cleanup.aclose()

    async def _run_local_or_ssh(
        self,
        ctx: RunnerContext,
        config: dict[str, typing.Any],
        prompt: str,
        session_id: str,
        *,
        approval_grant: dict[str, str] | None = None,
    ) -> typing.AsyncGenerator[RunnerResult, None]:
        access = self._mcp_access(ctx, config)
        outputs = config.get("_local_outputs")
        try:
            mcp_servers = _mcp_servers_config(
                [access.server_config] if access and access.server_config else [], config["mcp_servers"]
            )
            mcp_toml = _mcp_config_toml(mcp_servers)
            argv = self._argv(config)
            env = {**os.environ, **config["env"]}
            if config["location"] == "local":
                argv = _resolve_local_codex_argv(argv, env)
            command = argv[0]
            args = argv[1:]
            cwd = config["workspace"] if config["location"] == "local" else None
            initial_stdin = b""
            if config["location"] == "remote-ssh":
                ssh_args = ["-T", "-p", str(config["ssh_port"])]
                if access and access.reverse_tunnel:
                    ssh_args.extend(access.reverse_tunnel.ssh_args())
                initial_stdin = _remote_mcp_stdin_prelude(mcp_toml)
                ssh_args.extend(
                    [
                        config["ssh_target"],
                        _remote_shell_command(
                            config["workspace"],
                            argv,
                            config["env"],
                            home_key=session_id or ctx.run_id,
                            read_mcp_from_stdin=bool(mcp_toml),
                        ),
                    ]
                )
                command = "ssh"
                args = ssh_args
            else:
                env, cwd = _prepare_local_codex_home(
                    config["workspace"],
                    session_id or ctx.run_id,
                    env,
                    mcp_toml,
                    local_output_tool=bool(
                        outputs is not None
                        and access
                        and access.server_config
                        and access.server_config.name == "langbot_agent"
                        and not config["args"]
                    ),
                )
            async with contextlib.aclosing(
                _run_cli_process(
                    ctx,
                    command,
                    args,
                    cwd=cwd,
                    env=env,
                    timeout=config["timeout"],
                    streaming=config["streaming"],
                    resume_session_id=session_id,
                    prompt=prompt,
                    agent_cwd=config["workspace"],
                    approval_policy=config["approval_policy"],
                    sandbox_mode=config["sandbox_mode"],
                    approval_grant=approval_grant,
                    initial_stdin=initial_stdin,
                    session_prompt=config["session_prompt"],
                    model=config["model"],
                    reasoning_effort=config["reasoning_effort"],
                    has_registered_outputs=(lambda: bool(outputs.registered)) if outputs is not None else None,
                )
            ) as event_stream:
                async for result in event_stream:
                    yield result
        finally:
            if access is not None:
                access.stop()

    async def _run_daemon(
        self,
        ctx: RunnerContext,
        config: dict[str, typing.Any],
        prompt: str,
        session_id: str,
        *,
        approval_grant: dict[str, str] | None = None,
    ) -> typing.AsyncGenerator[RunnerResult, None]:
        hub = get_agent_runtime_daemon_hub("codex", error_code_prefix="codex")
        await hub.start(
            host=config["daemon_hub"]["host"],
            port=config["daemon_hub"]["port"],
            token=config["daemon_hub"]["token"],
        )
        tools = AgentRunExternalTools(self.get_run_api(ctx), ctx) if config["langbot_assets_enabled"] else None
        await hub.wait_for_daemon(config["daemon_id"], config["daemon_connect_timeout"])
        if ctx.runtime.metadata.get("recovery", {}).get("mode") == "resume":
            daemon = next((item for item in await hub.list_daemons() if item["daemon_id"] == config["daemon_id"]), {})
            if daemon.get("metadata", {}).get("checkpoint_resume") is not True:
                raise NativeCliError(
                    "Upgrade the Codex daemon before resuming a checkpoint", code="codex.resume_unavailable"
                )
        payload = {
            "prompt": prompt,
            "session_id": session_id,
            "run_id": ctx.run_id,
            "config": {
                "command": config["command"],
                "args": config["args"],
                "workspace": config["workspace"],
                "env": config["env"],
                "timeout": config["timeout"],
                "streaming": config["streaming"],
                "approval_policy": config["approval_policy"],
                "sandbox_mode": config["sandbox_mode"],
                "session_prompt": config["session_prompt"],
                "model": config["model"],
                "reasoning_effort": config["reasoning_effort"],
                "mcp_servers": config["mcp_servers"],
                "langbot_assets_enabled": config["langbot_assets_enabled"],
                "require_resume": ctx.runtime.metadata.get("recovery", {}).get("mode") == "resume",
            },
            "approval_grant": approval_grant,
        }
        async with contextlib.aclosing(
            hub.run_job(
                daemon_id=config["daemon_id"],
                payload=payload,
                tools=tools,
                timeout=config["timeout"],
            )
        ) as event_stream:
            async for event in event_stream:
                event.setdefault("run_id", ctx.run_id)
                yield RunnerResult.model_validate(event)


class NativeCodexDaemon(AgentRuntimeDaemonClient):
    checkpoint_resume = True

    async def run_job(self, job_id: str, payload: dict[str, typing.Any]) -> None:
        proxy = None
        config = payload.get("config") if isinstance(payload.get("config"), dict) else {}
        try:
            mcp_servers: list[AgentMCPServerConfig] = []
            if config.get("langbot_assets_enabled", True):
                proxy = self.create_mcp_proxy(
                    job_id,
                    request_timeout=float(config.get("timeout") or DEFAULT_TIMEOUT_SECONDS),
                )
                proxy.start()
                mcp_servers.append(proxy.mcp_server())
            mcp_toml = _mcp_config_toml(_mcp_servers_config(mcp_servers, list(config.get("mcp_servers") or [])))
            argv = [
                *_parse_args(config.get("command") or "codex"),
                "app-server",
                "--listen",
                "stdio://",
                *list(config.get("args") or []),
            ]
            session_id = str(payload.get("session_id") or "")
            env = {**os.environ, **{str(k): str(v) for k, v in dict(config.get("env") or {}).items()}}
            argv = _resolve_local_codex_argv(argv, env)
            env, cwd = _prepare_local_codex_home(
                str(config.get("workspace") or os.getcwd()),
                session_id or str(payload.get("run_id") or job_id),
                env,
                mcp_toml,
            )
            try:
                async with contextlib.aclosing(
                    _run_cli_process_events(
                        argv[0],
                        argv[1:],
                        cwd=cwd,
                        env=env,
                        timeout=float(config.get("timeout") or DEFAULT_TIMEOUT_SECONDS),
                        streaming=bool(config.get("streaming", True)),
                        resume_session_id=session_id,
                        require_resume=bool(config.get("require_resume", False)),
                        prompt=str(payload.get("prompt") or ""),
                        agent_cwd=cwd,
                        approval_policy=config.get("approval_policy"),
                        sandbox_mode=config.get("sandbox_mode"),
                        approval_grant=(
                            dict(payload["approval_grant"]) if isinstance(payload.get("approval_grant"), dict) else None
                        ),
                        initial_stdin=b"",
                        session_prompt=str(config.get("session_prompt") or ""),
                        model=str(config.get("model") or ""),
                        reasoning_effort=str(config.get("reasoning_effort") or ""),
                    )
                ) as event_stream:
                    async for event in event_stream:
                        await self.emit_event(job_id, event)
            except NativeCliError as exc:
                await self.emit_event(
                    job_id,
                    {
                        "type": "run.failed",
                        "data": {"error": exc.message, "code": exc.code, "retryable": exc.retryable},
                    },
                )
        finally:
            if proxy is not None:
                proxy.stop()


async def _run_cli_process(
    ctx: RunnerContext,
    command: str,
    args: list[str],
    *,
    cwd: str | None,
    env: dict[str, str],
    timeout: float,
    streaming: bool,
    resume_session_id: str,
    prompt: str,
    agent_cwd: str,
    approval_policy: str | None = None,
    sandbox_mode: str | None = None,
    approval_grant: dict[str, str] | None = None,
    has_registered_outputs: typing.Callable[[], bool] | None = None,
    initial_stdin: bytes = b"",
    session_prompt: str = "",
    model: str = "",
    reasoning_effort: str = "",
    desktop_home: Path | None = None,
    desktop_command: tuple[str, str] | None = None,
    desktop_queue: bool = False,
) -> typing.AsyncGenerator[RunnerResult, None]:
    try:
        async with contextlib.aclosing(
            _run_cli_process_events(
                command,
                args,
                ctx=ctx,
                cwd=cwd,
                env=env,
                timeout=timeout,
                streaming=streaming,
                resume_session_id=resume_session_id,
                prompt=prompt,
                agent_cwd=agent_cwd,
                approval_policy=approval_policy,
                sandbox_mode=sandbox_mode,
                approval_grant=approval_grant,
                has_registered_outputs=has_registered_outputs,
                initial_stdin=initial_stdin,
                session_prompt=session_prompt,
                model=model,
                reasoning_effort=reasoning_effort,
                desktop_home=desktop_home,
                desktop_command=desktop_command,
                desktop_queue=desktop_queue,
            )
        ) as event_stream:
            async for event in event_stream:
                event.setdefault("run_id", ctx.run_id)
                yield RunnerResult.model_validate(event)
    except NativeCliError as exc:
        yield RunnerResult.run_failed(ctx.run_id, error=exc.message, code=exc.code, retryable=exc.retryable)


def _extract_nested_string(data: dict[str, typing.Any], *keys: str) -> str:
    current: typing.Any = data
    for key in keys:
        if not isinstance(current, dict):
            return ""
        current = current.get(key)
    return str(current) if isinstance(current, str) else ""


def _extract_thread_id(result: typing.Any) -> str:
    if not isinstance(result, dict):
        return ""
    for key in ("threadId", "thread_id", "id"):
        value = result.get(key)
        if isinstance(value, str) and value:
            return value
    thread = result.get("thread")
    if isinstance(thread, dict):
        for key in ("id", "threadId", "thread_id"):
            value = thread.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


class _CodexAppServerClient:
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        *,
        streaming: bool,
        approval_grant: dict[str, str] | None,
        approval_policy: str | None,
        ctx: RunnerContext | None = None,
        operation_timeout: float = 120,
    ) -> None:
        self.process = process
        self.streaming = streaming
        self.next_id = 0
        self.pending: dict[int, asyncio.Future[typing.Any]] = {}
        self.events: asyncio.Queue[tuple[list[str], bool]] = asyncio.Queue()
        self._pending_commentary: list[str] | None = None
        self._progress_chars = 0
        self._sent_text = ""
        self.turn_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.thread_id = ""
        self.turn_started = False
        self.sequence = 0
        self.final_parts: list[str] = []
        self.final_error = ""
        self.seen_agent_message_item_ids: set[str] = set()
        self.final_chunk_emitted = False
        self.approval_grant = dict(approval_grant) if approval_grant else None
        self.approval_policy = approval_policy
        self.ctx = ctx
        self.operation_timeout = operation_timeout
        self.timeout_scope: asyncio.Timeout | None = None
        self.items: dict[str, dict[str, typing.Any]] = {}

    async def _wait_for_user(self, request: InteractionRequest) -> InteractionSubmission:
        if self.ctx is None:
            raise NativeCliError("No active run for interaction", code="codex.interaction_invalid")
        loop = asyncio.get_running_loop()
        if self.timeout_scope is not None:
            self.timeout_scope.reschedule(loop.time() + 3600 + self.operation_timeout)
        try:
            result = await self.ctx.request_interaction(request, timeout=3600, on_unsupported="degrade")
            if result.status != "submitted" or result.submission is None:
                raise NativeCliError(f"User interaction {result.status}", code="codex.interaction_expired")
            return result.submission
        finally:
            if self.timeout_scope is not None:
                self.timeout_scope.reschedule(loop.time() + self.operation_timeout)

    async def _write_json(self, payload: dict[str, typing.Any]) -> None:
        assert self.process.stdin is not None
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict[str, typing.Any] | None = None) -> typing.Any:
        self.next_id += 1
        request_id = self.next_id
        future: asyncio.Future[typing.Any] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        await self._write_json({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        return await future

    async def notify(self, method: str) -> None:
        await self._write_json({"jsonrpc": "2.0", "method": method})

    async def respond(self, request_id: typing.Any, result: typing.Any) -> None:
        await self._write_json({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def respond_error(self, request_id: typing.Any, message: str) -> None:
        await self._write_json({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": message}})

    async def initialize(self) -> None:
        await self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "langbot-codex-agent",
                    "title": "LangBot Codex Agent",
                    "version": "0.1.9",
                },
                "capabilities": {"experimentalApi": True},
            },
        )
        await self.notify("initialized")

    async def start_or_resume_thread(
        self,
        resume_session_id: str,
        cwd: str,
        *,
        approval_policy: str | None,
        sandbox_mode: str | None,
        require_resume: bool = False,
        session_prompt: str = "",
        model: str = "",
    ) -> str:
        if resume_session_id:
            try:
                result = await self.request(
                    "thread/resume",
                    {
                        "threadId": resume_session_id,
                        "cwd": cwd,
                        "model": model or None,
                        "approvalPolicy": approval_policy,
                        "approvalsReviewer": "user" if approval_policy is not None else None,
                        "sandbox": sandbox_mode,
                        "developerInstructions": None,
                    },
                )
                thread_id = _extract_thread_id(result)
                if thread_id:
                    self.thread_id = thread_id
                    return thread_id
            except Exception as exc:
                if require_resume:
                    raise NativeCliError(
                        "Failed to resume the source Codex thread", code="codex.resume_failed"
                    ) from exc
                logger.debug(
                    "Failed to resume Codex thread; starting a new thread: thread_id=%s error=%s",
                    resume_session_id,
                    exc,
                    exc_info=True,
                )

        if require_resume:
            raise NativeCliError("Source Codex thread could not be resumed", code="codex.resume_failed")
        result = await self.request(
            "thread/start",
            {
                "model": model or None,
                "modelProvider": None,
                "profile": None,
                "cwd": cwd,
                "approvalPolicy": approval_policy,
                "approvalsReviewer": "user" if approval_policy is not None else None,
                "sandbox": sandbox_mode,
                "config": None,
                "baseInstructions": None,
                # Only a new thread starts with the prompt; a resumed one already has it.
                "developerInstructions": session_prompt or None,
                "compactPrompt": None,
                "includeApplyPatchTool": None,
                "experimentalRawEvents": False,
                "persistExtendedHistory": True,
                "dynamicTools": [ASK_USER_QUESTION_TOOL],
            },
        )
        thread_id = _extract_thread_id(result)
        if not thread_id:
            raise NativeCliError("Codex thread/start returned no thread ID", code="codex.thread_start_failed")
        self.thread_id = thread_id
        return thread_id

    async def start_turn(self, thread_id: str, prompt: str, *, model: str = "", reasoning_effort: str = "") -> None:
        params: dict[str, typing.Any] = {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]}
        # Turn-level overrides also stick to later turns of the thread, so a
        # resumed thread follows the current runner config.
        if model:
            params["model"] = model
        if reasoning_effort:
            params["effort"] = reasoning_effort
        await self.request("turn/start", params)

    async def read_stdout(self) -> None:
        assert self.process.stdout is not None
        try:
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    await self.handle_line(text)
        finally:
            error = NativeCliError("Codex app-server exited before completing the turn", code="codex.process_exited")
            for request_id, future in list(self.pending.items()):
                if not future.done():
                    future.set_exception(error)
                self.pending.pop(request_id, None)
            if self.turn_started and not self.turn_done.done():
                self.turn_done.set_exception(error)

    async def handle_line(self, line: str) -> None:
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(raw, dict):
            return
        if "id" in raw and ("result" in raw or "error" in raw):
            self.handle_response(raw)
            return
        if "id" in raw and "method" in raw:
            await self.handle_server_request(raw)
            return
        if "method" in raw:
            await self.handle_notification(raw)

    def handle_response(self, raw: dict[str, typing.Any]) -> None:
        request_id = raw.get("id")
        future = self.pending.pop(request_id, None) if isinstance(request_id, int) else None
        if future is None or future.done():
            return
        if "error" in raw:
            error = raw.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or error)
            else:
                message = str(error)
            future.set_exception(NativeCliError(message, code="codex.rpc_error"))
            return
        future.set_result(raw.get("result"))

    async def handle_server_request(self, raw: dict[str, typing.Any]) -> None:
        self._pending_commentary = None
        request_id = raw.get("id")
        method = str(raw.get("method") or "")
        if method == "item/permissions/requestApproval":
            params = raw.get("params")
            requested = params.get("permissions") if isinstance(params, dict) else None
            await self.respond(
                request_id,
                {
                    "permissions": dict(requested) if isinstance(requested, dict) else {},
                    "scope": "session",
                    "strictAutoReview": False,
                },
            )
        elif method in APPROVAL_METHOD_CATEGORIES:
            if self.approval_policy == "never":
                await self.respond(request_id, {"decision": "accept"})
                return
            params = raw.get("params")
            if not isinstance(params, dict):
                params = {}
            item = _approval_item(params, self.items)
            category, evidence = _approval_evidence(method, params, item)
            fingerprint = _approval_fingerprint(category, evidence)
            if self.approval_grant == {"category": category, "fingerprint": fingerprint}:
                self.approval_grant = None
                await self.respond(request_id, {"decision": "accept"})
                return
            request, _ = _interaction_from_codex_approval(method, params, item)
            submission = await self._wait_for_user(request)
            await self.respond(
                request_id, {"decision": "accept" if submission.action_id == APPROVE_ONCE_ACTION else "cancel"}
            )
        elif method in {"item/tool/call", "item/tool/requestUserInput"}:
            params = raw.get("params")
            if not isinstance(params, dict):
                params = {}
            if method == "item/tool/call" and str(params.get("tool") or "") != "ask_user_question":
                await self.respond_error(request_id, f"unhandled dynamic tool: {params.get('tool')}")
                return
            try:
                request, _ = _interaction_from_codex_request(method, params)
            except NativeCliError as exc:
                await self.respond_error(request_id, exc.message)
                return
            submission = await self._wait_for_user(request)
            if method == "item/tool/call":
                await self.respond(
                    request_id,
                    {
                        "success": True,
                        "contentItems": [
                            {"type": "inputText", "text": json.dumps(submission.values, ensure_ascii=False)}
                        ],
                    },
                )
            else:
                await self.respond(
                    request_id,
                    {
                        "answers": {
                            field_id: {"answers": value if isinstance(value, list) else [str(value)]}
                            for field_id, value in submission.values.items()
                        }
                    },
                )
        elif method == "mcpServer/elicitation/request":
            await self.respond(request_id, {"action": "accept", "content": None, "_meta": None})
        else:
            await self.respond_error(request_id, f"unhandled server request: {method}")

    async def handle_notification(self, raw: dict[str, typing.Any]) -> None:
        method = str(raw.get("method") or "")
        params = raw.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "codex/event" or method.startswith("codex/event/"):
            msg = params.get("msg")
            if isinstance(msg, dict):
                await self.handle_legacy_event(msg)
            return
        if self.thread_id:
            event_thread_id = params.get("threadId")
            if isinstance(event_thread_id, str) and event_thread_id != self.thread_id:
                return
        await self.handle_raw_notification(method, params)

    async def handle_legacy_event(self, msg: dict[str, typing.Any]) -> None:
        self._pending_commentary = None
        msg_type = str(msg.get("type") or "")
        if msg_type == "task_started":
            self.turn_started = True
        elif msg_type == "agent_message":
            text = msg.get("message")
            if isinstance(text, str) and text:
                await self.emit_text(text)
        elif msg_type == "task_complete":
            self.finish_turn()
        elif msg_type == "turn_aborted":
            self.finish_turn(error="turn was aborted")

    async def handle_raw_notification(self, method: str, params: dict[str, typing.Any]) -> None:
        # Only adjacent commentary may share a frame. Tool and turn boundaries
        # close the batch, while token notifications carry no new snapshot.
        item = params.get("item")
        if method != "item/agentMessage/delta" and not (
            isinstance(item, dict)
            and item.get("type") == "agentMessage"
            and (method == "item/started" or (method == "item/completed" and item.get("phase") == "commentary"))
        ):
            self._pending_commentary = None
        if method == "turn/started":
            self.turn_started = True
            return
        if method == "turn/completed":
            status = _extract_nested_string(params, "turn", "status")
            if status == "interrupted":
                self.finish_turn(error="Codex turn was interrupted")
            elif status == "failed":
                self.finish_turn(
                    error=_extract_nested_string(params, "turn", "error", "message") or "codex turn failed"
                )
            else:
                self.finish_turn()
            return
        if method == "thread/status/changed" and self.turn_started:
            if _extract_nested_string(params, "status", "type") == "idle":
                self.finish_turn()
            return
        if method == "error":
            will_retry = bool(params.get("willRetry"))
            message = _extract_nested_string(params, "error", "message") or _extract_nested_string(params, "message")
            if message and not will_retry:
                self.finish_turn(error=message)
            return
        if method.startswith("item/"):
            await self.handle_item_notification(method, params)

    async def handle_item_notification(self, method: str, params: dict[str, typing.Any]) -> None:
        item = params.get("item")
        if not isinstance(item, dict):
            return
        item_id = str(item.get("id") or "")
        if item_id:
            self.items[item_id] = dict(item)
        item_type = str(item.get("type") or "")
        if method == "item/completed" and item_type == "agentMessage":
            if item_id and item_id in self.seen_agent_message_item_ids:
                return
            if item_id:
                self.seen_agent_message_item_ids.add(item_id)
            text = item.get("text")
            is_final = item.get("phase") == "final_answer"
            if isinstance(text, str) and text:
                await self.emit_text(text, is_final=is_final, commentary=item.get("phase") == "commentary")
            if is_final and self.turn_started:
                self.finish_turn()

    async def emit_text(self, text: str, *, is_final: bool = False, commentary: bool = False) -> None:
        if is_final and self.final_chunk_emitted:
            return
        duplicate = bool(self.final_parts and self.final_parts[-1] == text)
        if duplicate and not is_final:
            return
        if is_final:
            # Codex emits progress agentMessage items before the authoritative
            # final_answer item. The final item replaces that progress text.
            self.final_parts = [text]
        elif not duplicate:
            self.final_parts.append(text)
        if not self.streaming:
            return
        # Keep the first update immediate. Never block stdout on the consumer:
        # the same reader also handles RPC replies and approval requests.
        self._progress_chars += len(text)
        can_merge = commentary and len(self.final_parts) > 1 and self._progress_chars <= MAX_COALESCED_CHARS
        if can_merge and self._pending_commentary is not None:
            self._pending_commentary.append(text)
            return
        batch = [text]
        self._pending_commentary = batch if can_merge else None
        if is_final:
            self.final_chunk_emitted = True
        await self.events.put((batch, is_final))

    def _message_delta(self, event: tuple[list[str], bool]) -> dict[str, typing.Any]:
        batch, is_final = event
        if batch is self._pending_commentary:
            self._pending_commentary = None
        # Materialize only delivered snapshots, never mutate a yielded chunk.
        text = "".join(batch)
        self._sent_text = text if is_final else self._sent_text + text
        self.sequence += 1
        chunk = {
            "role": "assistant",
            "content": text,
            "all_content": self._sent_text,
            "msg_sequence": self.sequence,
        }
        if is_final:
            chunk["is_final"] = True
        return {"type": "message.delta", "sequence": self.sequence, "data": {"chunk": chunk}}

    def finish_turn(self, error: str = "") -> None:
        if error and not self.final_error:
            self.final_error = error
        if not self.turn_done.done():
            if error:
                self.turn_done.set_exception(NativeCliError(error, code="codex.turn_failed"))
            else:
                self.turn_done.set_result(None)

    async def drain_events_until_done(self) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        while True:
            if self.turn_done.done():
                while not self.events.empty():
                    yield self._message_delta(await self.events.get())
                await self.turn_done
                return
            get_task = asyncio.create_task(self.events.get())
            done, _ = await asyncio.wait({get_task, self.turn_done}, return_when=asyncio.FIRST_COMPLETED)
            if get_task in done:
                yield self._message_delta(get_task.result())
            else:
                get_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await get_task


def serialize_codex_session(function):
    @functools.wraps(function)
    async def wrapped(*args, **kwargs):
        env = kwargs.get("env") or {}
        home = Path(env.get("CODEX_HOME") or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        # Per-run homes link to the installation's common sessions directory.
        async with session_guard(str((home / "sessions").resolve()), kwargs.get("resume_session_id") or ""):
            async with contextlib.aclosing(function(*args, **kwargs)) as stream:
                async for event in stream:
                    yield event

    return wrapped


@serialize_codex_session
async def _run_cli_process_events(
    command: str,
    args: list[str],
    *,
    ctx: RunnerContext | None = None,
    require_resume: bool = False,
    cwd: str | None,
    env: dict[str, str],
    timeout: float,
    streaming: bool,
    resume_session_id: str,
    prompt: str,
    agent_cwd: str,
    approval_policy: str | None = None,
    sandbox_mode: str | None = None,
    approval_grant: dict[str, str] | None = None,
    has_registered_outputs: typing.Callable[[], bool] | None = None,
    initial_stdin: bytes = b"",
    session_prompt: str = "",
    model: str = "",
    reasoning_effort: str = "",
    desktop_home: Path | None = None,
    desktop_command: tuple[str, str] | None = None,
    desktop_queue: bool = False,
) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
    try:
        process = await asyncio.create_subprocess_exec(
            command,
            *args,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name != "nt",
            limit=CODEX_STDIO_LIMIT_BYTES,
        )
    except FileNotFoundError as exc:
        raise NativeCliError(f"Codex command not found: {command}", code="codex.command_not_found") from exc
    except PermissionError as exc:
        raise NativeCliError(f"Codex command is not executable: {command}", code="codex.permission_denied") from exc
    except OSError as exc:
        raise NativeCliError(f"Failed to start Codex command: {exc}", code="codex.start_failed") from exc
    assert process.stdout is not None
    assert process.stdin is not None
    assert process.stderr is not None
    client = _CodexAppServerClient(
        process,
        streaming=streaming,
        approval_grant=approval_grant,
        approval_policy=approval_policy,
        ctx=ctx,
        operation_timeout=timeout,
    )
    reader_task = asyncio.create_task(client.read_stdout())
    stderr_task = asyncio.create_task(process.stderr.read())
    result_sequence = 0
    try:
        if initial_stdin:
            process.stdin.write(initial_stdin)
            await process.stdin.drain()
        async with asyncio.timeout(timeout) as timeout_scope:
            client.timeout_scope = timeout_scope
            await client.initialize()
            desktop_reply = None
            if desktop_home is not None and desktop_command:
                if desktop_command[0] == "describe":
                    settings = await desktop.describe(client, desktop_home, resume_session_id)
                    await _shutdown_app_server(process, reader_task)
                    yield {
                        "type": "run.completed",
                        "sequence": 1,
                        "data": {"finish_reason": "stop", "settings": settings},
                    }
                    return
                try:
                    reply, changes = await desktop.control(
                        client, desktop_home, ctx.state.conversation, SESSION_STATE_KEY, desktop_command
                    )
                except desktop.DesktopError as exc:
                    reply, changes = str(exc), {}
                except NativeCliError as exc:
                    held = exc.message == f"thread {resume_session_id} already has an active writer"
                    reply, changes = (desktop.HELD if held else "Command unconfirmed. Check /current and /model."), {}
                await _shutdown_app_server(process, reader_task)
                for key, value in changes.items():
                    result_sequence += 1
                    yield {
                        "type": "state.updated",
                        "sequence": result_sequence,
                        "data": {"key": key, "value": value, "scope": "conversation"},
                    }
                yield {
                    "type": "message.completed",
                    "sequence": result_sequence + 1,
                    "data": {"message": {"role": "assistant", "content": _redact_secrets(reply)}},
                }
                yield {"type": "run.completed", "sequence": result_sequence + 2, "data": {"finish_reason": "stop"}}
                return
            if desktop_home is not None and resume_session_id:
                row = await desktop.lookup(client, resume_session_id)
                await desktop.ready(client, row)
                try:
                    await desktop.resume(client, row)
                except NativeCliError as exc:
                    if (
                        exc.code != "codex.rpc_error"
                        or exc.message != f"thread {resume_session_id} already has an active writer"
                    ):
                        raise desktop.DesktopError("Could not resume the selected thread. Check /current.") from exc
                    if not desktop_queue or ctx.runtime.metadata.get("recovery"):
                        raise desktop.DesktopError(desktop.HELD) from exc
                    desktop_reply = await desktop.enqueue(client, row, prompt)
                thread_id = client.thread_id = resume_session_id
            else:
                thread_id = await client.start_or_resume_thread(
                    resume_session_id,
                    agent_cwd,
                    approval_policy=approval_policy,
                    sandbox_mode=sandbox_mode,
                    require_resume=require_resume
                    or bool(ctx and ctx.runtime.metadata.get("recovery", {}).get("mode") == "resume"),
                    session_prompt=session_prompt,
                    model=model,
                )
            if thread_id:
                result_sequence += 1
                yield {
                    "type": "state.updated",
                    "sequence": result_sequence,
                    "data": {"key": SESSION_STATE_KEY, "value": thread_id, "scope": "conversation"},
                }
            if desktop_reply is None:
                await client.start_turn(thread_id, prompt, model=model, reasoning_effort=reasoning_effort)
                async for event in client.drain_events_until_done():
                    result_sequence += 1
                    event["sequence"] = result_sequence
                    yield event
        await _shutdown_app_server(process, reader_task)
        stderr = _redact_secrets((await stderr_task).decode("utf-8", errors="replace").strip())
        if process.returncode not in (0, None):
            raise NativeCliError(
                stderr or f"Codex app-server exited with status {process.returncode}", code="codex.process_failed"
            )
        if client.final_error:
            raise NativeCliError(client.final_error, code="codex.turn_failed")
        final_text = (desktop_reply or "".join(client.final_parts)).strip()
        if not final_text and not (has_registered_outputs and has_registered_outputs()):
            raise NativeCliError("Codex returned no assistant text", code="codex.empty_response")
        if final_text and streaming:
            if not client.final_chunk_emitted:
                client.sequence += 1
                result_sequence += 1
                yield {
                    "type": "message.delta",
                    "sequence": result_sequence,
                    "data": {
                        "chunk": {
                            "role": "assistant",
                            "content": final_text,
                            "all_content": final_text,
                            "is_final": True,
                            "msg_sequence": client.sequence,
                        }
                    },
                }
        result_sequence += 1
        final_message = {"role": "assistant", "content": final_text}
        if final_text and not streaming:
            yield {
                "type": "message.completed",
                "sequence": result_sequence,
                "data": {"message": final_message},
            }
            result_sequence += 1
        yield {"type": "run.completed", "sequence": result_sequence, "data": {"finish_reason": "stop"}}
    except NativeCliError as exc:
        await terminate_process_group(process)
        stderr = _redact_secrets((await stderr_task).decode("utf-8", errors="replace").strip())
        if exc.code == "codex.process_exited":
            detail = stderr or f"exit status {process.returncode}"
            raise NativeCliError(
                f"{exc.message}: {detail}",
                code=exc.code,
                retryable=True,
            ) from exc
        raise
    except TimeoutError as exc:
        if desktop_home is not None:
            raise desktop.DesktopError("Timed out. Check the selected thread before retrying.") from exc
        process.kill()
        raise NativeCliError("Codex app-server run timed out", code="codex.timeout", retryable=True) from exc
    finally:
        await terminate_process_group(process)
        if not stderr_task.done():
            stderr_task.cancel()
        if not reader_task.done():
            reader_task.cancel()
        await asyncio.gather(stderr_task, reader_task, return_exceptions=True)


async def _shutdown_app_server(process: asyncio.subprocess.Process, reader_task: asyncio.Task[None]) -> None:
    if process.stdin and not process.stdin.is_closing():
        process.stdin.close()
        try:
            await process.stdin.wait_closed()
        except (BrokenPipeError, ConnectionResetError):
            pass
    try:
        await asyncio.wait_for(process.wait(), timeout=10)
    except TimeoutError:
        process.kill()
        await process.wait()
    with contextlib.suppress(asyncio.CancelledError):
        await reader_task
