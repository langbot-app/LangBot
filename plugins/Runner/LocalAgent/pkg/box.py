"""LocalAgent's sandbox policy and explicit file preparation/delivery."""

import asyncio
import json
import logging
import re
from string import Formatter

from langbot_plugin.api.entities.builtin.provider.message import ContentElement
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException

from .agent_core.types import NonRetryableToolError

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
        self.binding = None
        self.file_ids = []
        self._delivered = set()
        self._delivery_failure = None
        self._export_lock = asyncio.Lock()
        self._prepare_lock = asyncio.Lock()
        self._prepared = False

    def install_tool(self, tools, executor):
        from langbot_plugin.api.entities.builtin.resource.tool import LLMTool

        description = "Export selected absolute sandbox file paths. Validates all files, accepts attachments, then cleans up selected files. Required for file delivery."
        tools.append(
            LLMTool(
                name="export_box_files",
                human_desc=description,
                description=description,
                parameters={
                    "type": "object",
                    "properties": {
                        "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20}
                    },
                    "required": ["paths"],
                    "additionalProperties": False,
                },
                func=self.export_files,
            )
        )
        executor.allowed_tools.add("export_box_files")
        executor.local_tools["export_box_files"] = self.export_files

    async def export_files(self, paths):
        # Parallel tool calls share this run's delivery state.
        async with self._export_lock:
            if self._delivery_failure is not None:
                raise self._delivery_failure
            await self.prepare()
            try:
                selected = getattr(self.ctx, "export_selected_box_files", None)
                files = await selected(paths) if callable(selected) else None
                if files is None:
                    # Older SDK or Host. None means no export has been attempted.
                    # Preserve the old run-wide pending list, including earlier files.
                    files = await self.ctx.export_box_files(paths)
            except PermissionError as exc:
                raise NonRetryableToolError(str(exc)) from exc
            except Exception as exc:
                error = exc.error.model_dump() if isinstance(exc, AgentAPIException) else {}
                # A remote Box can relay the versioned frame in message text.
                frame = re.fullmatch(
                    r"(?:(?:ActionCallError|BoxExportError|BoxValidationError): )*LANGBOT_EXPORT_V1:(\{.*\})",
                    str(exc)[:16384],
                    re.DOTALL,
                )
                if frame:
                    try:
                        error = json.loads(frame[1])
                    except ValueError:
                        pass
                if isinstance(error, dict) and error.get("code") == "box.export.invalid_response":
                    raise NonRetryableToolError(str(error.get("message", exc))) from exc
                if isinstance(error, dict) and str(error.get("code", "")).startswith("box.export.") and not frame:
                    # The Host can also deliver the export diagnostics as a structured
                    # error; restore the versioned frame so the model still sees
                    # the limits and retained files it needs to repair the export.
                    raise RuntimeError("LANGBOT_EXPORT_V1:" + json.dumps(error, ensure_ascii=False)) from exc
                raise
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

    async def prepare(self):
        async with self._prepare_lock:
            if self._prepared:
                return
            await self._prepare()
            self._prepared = True

    async def call_tool(self, tool_name, parameters):
        if tool_name in SANDBOX_TOOLS:
            await self.prepare()
        result = await self.api.call_tool(tool_name=tool_name, parameters=parameters)
        if tool_name in SANDBOX_TOOLS:
            payload = result if isinstance(result, dict) else {"result": result}
            result = {**payload, "sandbox_instructions": self._instructions(), "sandbox_outbox": self.binding.outbox}
        return result

    def _instructions(self):
        return (
            f"Prefer storing generated artifacts in {self.binding.outbox}/; create it if needed. "
            "To deliver files, explicitly call export_box_files with their absolute paths and confirm success before finishing. "
            "Writing a file does not deliver it. Fix reported errors and retry the tool; no automatic export occurs."
        )

    async def _prepare(self):
        status = await self.api.get_box_status()
        if not status.available:
            raise RuntimeError(status.reason or "Box is unavailable")
        template = self.ctx.config.get("box-session-id-template", "{launcher_type}_{launcher_id}")
        key = status.required_reuse_key or resolve_reuse_key(self.ctx, template)
        # Always try acquisition even at zero remaining capacity: reuse does not consume another slot.
        mounts = (self.ctx.config.get("box-local-mounts") or "").split(",")
        names = [name.strip() for name in mounts if name.strip()]
        if names:
            raise RuntimeError(
                "Local Box mounts ('box-local-mounts') are no longer supported; "
                "remove them from the runner configuration."
            )
        open_box = getattr(self.ctx, "open_box", None)
        if callable(open_box):
            self.binding = await open_box(key)
        else:
            box = await self.api.acquire_box(key)
            self.binding = await self.ctx.bind_box(box.id)
        files = []
        import_failure = None
        if self.ctx.input.attachments:
            try:
                files = await self.ctx.import_box_attachments()
            except Exception as exc:
                # An attachment that cannot be copied into the sandbox (too large,
                # expired URL, unreadable platform media...) must not abort the run:
                # the model still receives it as input content, only without a
                # sandbox path.
                logger.warning("Input attachments were not imported into the sandbox: %s", exc)
                import_failure = str(exc)[:300] or type(exc).__name__
        by_ref = {item.id: item for item in files}
        for attachment in self.ctx.input.attachments:
            if attachment.ref in by_ref:
                item = by_ref[attachment.ref]
                attachment.path, attachment.size = item.path, item.size
        if files:
            self.ctx.input.contents = [c for c in self.ctx.input.contents if c.type not in {"file_url", "file_base64"}]
        self.ctx.input.contents.append(ContentElement.from_text(self._instructions()))
        if import_failure:
            self.ctx.input.contents.append(
                ContentElement.from_text(
                    "The user's attachments could not be copied into the sandbox "
                    f"({import_failure}); they have no sandbox path. Use them as provided in this message, "
                    "or tell the user if a task needs the file inside the sandbox."
                )
            )
