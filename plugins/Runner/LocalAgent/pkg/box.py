"""LocalAgent's sandbox policy and explicit file preparation/delivery."""

import asyncio
import logging
from string import Formatter

from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException

from .agent_core.types import NonRetryableToolError
from .model_calling import is_deadline_exceeded_error

logger = logging.getLogger(__name__)

SANDBOX_TOOLS = frozenset({"exec", "read", "write", "edit", "glob", "grep"})


def resolve_reuse_key(ctx, template: str) -> str:
    if not isinstance(template, str) or not template.strip():
        raise ValueError("Box reuse template must not be empty")
    conversation = ctx.conversation
    target = ctx.delivery.reply_target or {}
    variables = {
        **ctx.variables,
        "global": "global",
        "run_id": ctx.run_id,
        "query_id": ctx.variables.get("query_id", ctx.run_id),
        "event_id": ctx.event.event_id,
        "event_type": ctx.event.event_type,
        "launcher_type": (conversation.launcher_type if conversation else None) or target.get("target_type"),
        "launcher_id": (conversation.launcher_id if conversation else None) or target.get("target_id"),
        "sender_id": (conversation.sender_id if conversation else None) or (ctx.actor.actor_id if ctx.actor else None),
        "conversation_id": ctx.variables.get("conversation_id")
        or (conversation.conversation_id if conversation else None),
        "bot_id": (conversation.bot_id if conversation else None) or ctx.event.data.get("bot_uuid"),
    }
    # Interpolate named scalar fields, never Python expressions or object access.
    if template == "{launcher_type}_{launcher_id}" and getattr(conversation, "session_id", None):
        variables["session_id"] = conversation.session_id
        template = "{session_id}"
    for _, name, spec, conversion in Formatter().parse(template):
        if name is not None and (name not in variables or variables[name] is None or spec or conversion):
            raise ValueError(f"Unavailable or invalid Box template variable: {name}")
    key = template.format_map(variables)
    if not key.strip() or len(key) > 1024:
        raise ValueError("Box reuse key must contain 1 to 1024 characters")
    return key


class LocalAgentBox:
    def __init__(self, ctx, api):
        self.ctx = ctx
        self.api = api
        caps = getattr(getattr(ctx, "context", None), "available_apis", None)
        # Chat returns Box handles on message.completed even without a platform
        # reply target. Only private, non-automatic runs stop at registration.
        self._register_only = getattr(caps, "output_reply", None) is False and not ctx.delivery.automatic_reply
        self._can_publish = getattr(caps, "output_commit", False) is True
        # Older SDKs and Hosts expose only explicit attachment import.
        planner = getattr(ctx, "planned_box_files", None)
        self.files = planner() if planner else None
        self.binding = None
        self.file_ids = []
        self._delivered = set()
        self._delivery_failure = None
        self._export_lock = asyncio.Lock()
        self._prepare_lock = asyncio.Lock()
        self._import_result = None

    @property
    def tool_names(self):
        names = {"export_box_files"}
        if self.ctx.input.attachments and self.files is None:
            names.add("prepare_box_attachments")
        return names

    def install_tool(self, tools, executor):
        from langbot_plugin.api.agent_tools.external_tools import ExportBoxArgs
        from langbot_plugin.api.entities.builtin.resource.tool import LLMTool

        def add(name, description, parameters, func):
            tools.append(
                LLMTool(
                    name=name,
                    human_desc=description,
                    description=description,
                    parameters={**parameters, "additionalProperties": False},
                    func=func,
                )
            )
            executor.allowed_tools.add(name)
            executor.local_tools[name] = func

        description = (
            "Export selected absolute sandbox file paths. Validates all files, accepts attachments, "
            "then cleans up selected files. Required for file delivery."
        )
        if self._register_only:
            description = (
                "Register selected absolute sandbox file paths as temporary run files. Does not reply or publish."
            )
            if self._can_publish:
                description += " To publish requested outputs, call langbot_commit_run_files with their returned IDs."
        if self.files is not None and not self.ctx.input.attachments:
            description += f" Write generated files under {self.files.outbox}/ in the first command."
        add(
            "export_box_files",
            description,
            ExportBoxArgs.model_json_schema(),
            self.export_files,
        )
        if "prepare_box_attachments" in self.tool_names:
            add(
                "prepare_box_attachments",
                "Only if a sandbox command needs input files, call this first with {} and wait for the returned "
                "ref-to-path mapping before constructing the command. Never guess paths. For reading alone, "
                "use langbot_read_input_attachment when available.",
                {"type": "object", "properties": {}},
                self.prepare_attachments,
            )

    async def export_files(self, paths):
        # Parallel tool calls share this run's delivery state.
        async with self._export_lock:
            if self._delivery_failure is not None:
                raise self._delivery_failure
            await self.prepare()
            try:
                files = await self.ctx.export_selected_box_files(paths)
            except PermissionError as exc:
                raise NonRetryableToolError(str(exc)) from exc
            except AgentAPIException as exc:
                if exc.error.code == "box.export.invalid_response":
                    raise NonRetryableToolError(exc.error.message) from exc
                raise
            if self._register_only:
                return {
                    "status": "registered",
                    "items": [{"id": item.id, "name": item.name, "warning": item.warning} for item in files],
                }
            ids = [item.id for item in files if item.id not in self._delivered]
            if self.ctx.delivery.automatic_reply:
                self.file_ids = list(dict.fromkeys(self.file_ids + ids))
            elif ids:
                try:
                    await self.ctx.reply_files(ids)
                except BaseException as exc:
                    if isinstance(exc, Exception):
                        self._delivery_failure = NonRetryableToolError(
                            "Files were accepted by Core, but platform delivery failed; do not regenerate or resend them. "
                            + str(exc)
                        )
                    else:
                        self._delivery_failure = exc
                    raise self._delivery_failure from exc
                self._delivered.update(ids)
            return {"status": "accepted", "items": [item.model_dump() for item in files]}

    def needed(self, allowed_tools: set[str]) -> bool:
        return (
            self.ctx.config.get("box-enabled", True)
            and not SANDBOX_TOOLS.isdisjoint(allowed_tools)
            and self.ctx.context.available_apis.box
        )

    async def prepare(self, *, retry_import=False):
        if self.files is not None:
            self._check_mounts()
            self.binding = await self.files.open(self.ctx, self._reuse_key)
            return {}
        # Compatibility with Hosts that do not issue run file plans.
        previous = self._import_result
        async with self._prepare_lock:
            if self.binding is None:
                self.binding = await self._open()
            if not self.ctx.input.attachments:
                return {}
            if self._import_result is not None:
                # Concurrent waiters share the same receipt, including failures. Only a subsequent
                # explicit request can retry. Don't echo all input paths on every command.
                if not retry_import:
                    return {}
                if previous is not self._import_result or "sandbox_import_error" not in previous:
                    return self._import_result
            self._import_result = await self._import_attachments()
            return self._import_result

    async def _import_attachments(self):
        try:
            refs = list(dict.fromkeys(item.ref for item in self.ctx.input.attachments))
            if not all(refs):
                raise ValueError("Missing input attachment reference")
            files = await self.ctx.import_box_attachments(refs)
            if len(files) != len(refs) or {file.id for file in files if file.path} != set(refs):
                raise ValueError("Invalid input attachment paths in the Box import receipt")
        except Exception as exc:
            if is_deadline_exceeded_error(exc):
                raise
            logger.warning("Input attachments were not imported into the sandbox: %s", exc)
            reason = str(exc)[:300] or type(exc).__name__
            return {
                "sandbox_import_error": (
                    f"Attachments could not be copied into the sandbox ({reason}). "
                    "Do not guess paths. Retry prepare_box_attachments or read the original input by ref if available."
                )
            }
        self.ctx.input.apply_box_imports(files)
        return {"sandbox_attachments": [{"ref": file.id, "path": file.path} for file in files]}

    async def prepare_attachments(self):
        # The model's first message is already frozen. Report paths in the tool turn.
        receipt = await self.prepare(retry_import=True)
        return self._sandbox_result({}, receipt)

    def _sandbox_result(self, payload, receipt):
        result = dict(payload) if isinstance(payload, dict) else {"result": payload}
        result.pop("sandbox_attachments", None)
        result.pop("sandbox_import_error", None)
        result.update(receipt)
        result.update(sandbox_instructions=self._instructions(), sandbox_outbox=self.binding.outbox)
        return result

    async def call_tool(self, tool_name, parameters):
        if tool_name not in SANDBOX_TOOLS:
            return await self.api.call_tool(tool_name=tool_name, parameters=parameters)
        receipt = await self.prepare()
        result = await self.api.call_tool(tool_name=tool_name, parameters=parameters)
        return self._sandbox_result(result, receipt)

    def _instructions(self):
        if self._register_only:
            text = "Use export_box_files to register selected paths for this run. There is no chat delivery."
            if self._can_publish:
                text += " Only when asked to publish, pass selected file IDs to langbot_commit_run_files."
            return text
        if self.files is not None:
            return "Deliver selected outputs with export_box_files. An input path is not an exported file ID."
        return (
            f"Prefer storing generated artifacts in {self.binding.outbox}/; create it if needed. "
            "To deliver files, explicitly call export_box_files with their absolute paths and confirm success before finishing. "
            "Writing a file does not deliver it. Fix reported errors and retry the tool; no automatic export occurs."
        )

    def _reuse_key(self):
        template = self.ctx.config.get("box-session-id-template", "{launcher_type}_{launcher_id}")
        return resolve_reuse_key(self.ctx, template)

    def _check_mounts(self):
        mounts = (self.ctx.config.get("box-local-mounts") or "").split(",")
        names = [name.strip() for name in mounts if name.strip()]
        if names:
            raise RuntimeError(
                "Local Box mounts ('box-local-mounts') are no longer supported; "
                "remove them from the runner configuration."
            )

    async def _open(self):
        status = await self.api.get_box_status()
        if not status.available:
            raise RuntimeError(status.reason or "Box is unavailable")
        self._check_mounts()
        return await self.ctx.open_box(status.required_reuse_key or self._reuse_key())
