"""Box APIs bound to the current authorized invocation."""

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
    async def get_box_status(self) -> BoxStatus:
        return BoxStatus.model_validate(await self._run_action(Action.GET_BOX_STATUS))

    async def list_boxes(self) -> list[BoxSession]:
        result = await self._run_action(Action.LIST_BOXES)
        return [BoxSession.model_validate(item) for item in result["items"]]

    async def acquire_box(
        self, reuse_key: str, options: dict | None = None
    ) -> BoxSession:
        return BoxSession.model_validate(
            await self._run_action(
                Action.ACQUIRE_BOX, reuse_key=reuse_key, options=options or {}
            )
        )

    async def bind_box(self, box_id: str) -> BoxBinding:
        return BoxBinding.model_validate(
            await self._run_action(Action.BIND_BOX, box_id=box_id)
        )

    async def open_box(self, reuse_key: str, options: dict | None = None) -> BoxBinding:
        """Ask the Host to acquire and bind under one run-scoped operation."""
        self._require_context_api("box")
        return BoxBinding.model_validate(
            await self._run_action(
                Action.OPEN_BOX, reuse_key=reuse_key, options=options or {}
            )
        )

    async def import_box_attachments(
        self, attachment_ids: list[str] | None = None
    ) -> list[BoxFile]:
        result = await self._run_action(
            Action.IMPORT_BOX_ATTACHMENTS, attachment_ids=attachment_ids
        )
        return [BoxFile.model_validate(item) for item in result["items"]]

    async def _export_files(self, paths: list[str]):
        try:
            return await self._run_action(Action.EXPORT_BOX_FILES, paths=paths)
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
