"""Register, read, publish or reply with files owned by this invocation."""

import base64

from langbot_plugin.api.entities.builtin.runner.files import RunFile
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action


class RunnerOutputAPIMixin:
    async def register_run_output(
        self, filename: str, content: bytes, *, mime_type: str, upload_id: str
    ) -> RunFile:
        """Register output bytes; retry the same file with the same upload ID."""
        self._require_context_api("run_outputs")
        if not isinstance(content, bytes) or len(content) > 10 * 1024 * 1024:
            raise ValueError("Run output must be bytes within 10 MiB")
        result = await self._run_action(
            Action.REGISTER_RUN_OUTPUT,
            filename=filename,
            content_base64=base64.b64encode(content).decode("ascii"),
            mime_type=mime_type,
            upload_id=upload_id,
        )
        return RunFile.model_validate(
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
        """Read bounded text or structured media from this run's registered file."""
        if not self._context_api_enabled("run_outputs"):
            self._require_context_api("output_read")
        result = await self._run_action(
            Action.READ_RUN_FILE,
            file_id=file_id,
            mode=mode,
            offset=offset,
            max_chars=max_chars,
            page_start=page_start,
            page_end=page_end,
        )
        return self._expect_key(result, "contents", Action.READ_RUN_FILE)

    async def commit_run_files(self, file_ids: list[str]) -> list[RunFile]:
        """Publish selected files under the producer's frozen Host policy."""
        self._require_context_api("run_outputs")
        self._require_context_api("output_commit")
        result = await self._run_action(Action.COMMIT_RUN_FILES, file_ids=file_ids)
        return [
            RunFile.model_validate(item)
            for item in self._expect_key(result, "items", Action.COMMIT_RUN_FILES)
        ]

    async def reply_files(self, file_ids: list[str]):
        """Explicitly reply with files registered by this invocation."""
        self._require_context_api("run_outputs")
        self._require_context_api("output_reply")
        result = await self._run_action(
            Action.CALL_PLATFORM_API,
            action="send_message",
            context_tool="event_reply",
            params={"message": []},
            file_ids=file_ids,
        )
        return result["result"]
