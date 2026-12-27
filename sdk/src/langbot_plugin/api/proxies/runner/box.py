"""Box APIs bound to the current authorized invocation."""

import base64

from langbot_plugin.api.entities.builtin.runner.box import (
    BoxStatus,
    BoxSession,
    BoxBinding,
    BoxFile,
    box_export_error,
    box_export_frame,
    invalid_box_selection,
)
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action


class RunnerBoxAPIMixin:
    async def _box_call(self, rpc_action, **data):
        options = {}
        if rpc_action in {
            Action.READ_RUN_FILE,
            Action.COMMIT_RUN_FILES,
        } and not self._context_api_enabled("run_outputs"):
            self._require_context_api("box")
        if rpc_action in {
            Action.EXPORT_BOX_FILES,
            Action.REGISTER_RUN_OUTPUT,
            Action.READ_RUN_FILE,
            Action.COMMIT_RUN_FILES,
        }:
            options["cancel_peer_on_cancel"] = True
        return await self._api.plugin_runtime_handler.call_action(
            rpc_action,
            {"run_id": self.run_id, **data},
            self._bounded_timeout(default=180.0),
            **options,
        )

    async def get_box_status(self) -> BoxStatus:
        return BoxStatus.model_validate(await self._box_call(Action.GET_BOX_STATUS))

    async def list_boxes(self) -> list[BoxSession]:
        result = await self._box_call(Action.LIST_BOXES)
        return [BoxSession.model_validate(item) for item in result["items"]]

    async def acquire_box(
        self, reuse_key: str, options: dict | None = None
    ) -> BoxSession:
        return BoxSession.model_validate(
            await self._box_call(
                Action.ACQUIRE_BOX, reuse_key=reuse_key, options=options or {}
            )
        )

    async def bind_box(self, box_id: str) -> BoxBinding:
        return BoxBinding.model_validate(
            await self._box_call(Action.BIND_BOX, box_id=box_id)
        )

    async def open_box(self, reuse_key: str, options: dict | None = None) -> BoxBinding:
        """Ask the Host to acquire and bind under one run-scoped operation."""
        self._require_context_api("box")
        return BoxBinding.model_validate(
            await self._box_call(
                Action.OPEN_BOX, reuse_key=reuse_key, options=options or {}
            )
        )

    async def import_box_attachments(
        self, attachment_ids: list[str] | None = None
    ) -> list[BoxFile]:
        result = await self._box_call(
            Action.IMPORT_BOX_ATTACHMENTS, attachment_ids=attachment_ids
        )
        return [BoxFile.model_validate(item) for item in result["items"]]

    async def _export_files(self, paths: list[str]):
        try:
            return await self._box_call(Action.EXPORT_BOX_FILES, paths=paths)
        except AgentAPIException as exc:
            error = box_export_error(exc)
            if error is None:
                raise
            # Keep the original text relay intact. Structured errors need the
            # frame as well because MCP and other tool adapters only see str().
            text = box_export_frame(error) if error is exc.error else str(exc)
            raise AgentAPIException(error, display_message=text) from exc

    async def export_box_files(self, paths: list[str]) -> list[BoxFile]:
        """Register selected paths and return every pending output, including earlier batches."""
        result = await self._export_files(paths)
        return [
            BoxFile.model_validate({**item, "warning": result.get("warning")})
            for item in result["items"]
        ]

    async def export_selected_box_files(self, paths: list[str]) -> list[BoxFile]:
        """Return just the pending handles from this selection, in path order."""
        self._require_context_api("box")
        # An export may consume the source files. Never retry or infer a batch
        # from names, list order, or a diff of prior responses.
        result = await self._export_files(paths)
        try:
            selected, items = result["selected_ids"], result["items"]
            if not isinstance(selected, list) or not isinstance(items, list):
                raise ValueError
            if (
                len(selected) > len(paths)
                or not all(isinstance(key, str) and key for key in selected)
                or len(set(selected)) != len(selected)
            ):
                raise ValueError
            by_id = {item["id"]: item for item in items}
            if len(by_id) != len(items):
                raise ValueError
            return [
                BoxFile.model_validate({**by_id[key], "warning": result.get("warning")})
                for key in selected
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise AgentAPIException(invalid_box_selection()) from exc

    async def register_run_output(
        self, filename: str, content: bytes, *, mime_type: str, upload_id: str
    ) -> BoxFile:
        """Register output bytes; retry the same file with the same upload ID."""
        self._require_context_api("run_outputs")
        if not isinstance(content, bytes) or len(content) > 10 * 1024 * 1024:
            raise ValueError("Run output must be bytes within 10 MiB")
        result = await self._box_call(
            Action.REGISTER_RUN_OUTPUT,
            filename=filename,
            content_base64=base64.b64encode(content).decode("ascii"),
            mime_type=mime_type,
            upload_id=upload_id,
        )
        return BoxFile.model_validate(
            self._expect_key(result, "file", Action.REGISTER_RUN_OUTPUT)
        )

    async def read_run_file(
        self,
        file_id: str,
        *,
        mode: str = "auto",
        offset: int = 0,
        max_chars: int = 8192,
        page_start: int = 1,
        page_end: int | None = None,
    ) -> list[dict]:
        """Read bounded text or structured media from this run's exported file."""
        result = await self._box_call(
            Action.READ_RUN_FILE,
            file_id=file_id,
            mode=mode,
            offset=offset,
            max_chars=max_chars,
            page_start=page_start,
            page_end=page_end,
        )
        return self._expect_key(result, "contents", Action.READ_RUN_FILE)

    async def commit_run_files(self, file_ids: list[str]) -> list[BoxFile]:
        """Publish selected files under the producer's frozen Host policy."""
        result = await self._box_call(Action.COMMIT_RUN_FILES, file_ids=file_ids)
        return [
            BoxFile.model_validate(item)
            for item in self._expect_key(result, "items", Action.COMMIT_RUN_FILES)
        ]

    async def reply_files(self, file_ids: list[str]):
        """Explicitly reply with files exported by this invocation."""
        result = await self._box_call(
            Action.CALL_PLATFORM_API,
            action="send_message",
            context_tool="event_reply",
            params={"message": []},
            file_ids=file_ids,
        )
        return result["result"]
