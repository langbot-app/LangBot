from __future__ import annotations

import json
from typing import Any

from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.api.entities.builtin.provider import session as provider_session

from powercontext_client import PowerContextError


class Remember(Tool):
    async def call(
        self,
        params: dict[str, Any],
        session: provider_session.Session,
        query_id: int,
    ) -> str:
        text = params.get("text", "")
        kind = params.get("kind", "fact")
        reason = params.get("reason")
        if not isinstance(text, str) or not text.strip():
            return "Error: text is required."
        if len(text.strip().encode("utf-8")) > 8192:
            return "Error: text must not exceed 8192 UTF-8 bytes."
        if not isinstance(kind, str) or not kind.strip() or len(kind.strip()) > 128:
            return "Error: kind must be a non-empty string of at most 128 characters."
        if reason is not None and (not isinstance(reason, str) or len(reason) > 512):
            return "Error: reason must be a string of at most 512 characters."

        try:
            settings = self.plugin.settings()
            resolved = await self.plugin.resolve_query(
                session=session,
                query_id=query_id,
                create_project=True,
            )
            response = await settings.new_client().remember(
                scope_id=resolved.scope_id,
                kind=kind.strip(),
                text=text.strip(),
                reason=reason.strip()
                if isinstance(reason, str) and reason.strip()
                else None,
            )
        except PowerContextError as exc:
            return f"Error: {exc.safe_summary()}"
        except Exception as exc:
            return f"Error: {str(exc)[:300]}"

        receipt_text = _memory_receipt(response.data, resolved.scope_id)
        if not receipt_text:
            return "Error: PowerContext returned no memory reference. Verify with recall before retrying."
        if (
            getattr(session, "host_trigger", None) == "schedule"
            and settings.capture_project_writes
            and response.data.get("changed") is True
        ):
            # Capture only the explicitly approved fact. Never capture the assignment or handoff.
            try:
                source_id = self.plugin.source_id(
                    query_uuid=session.schedule_run_uuid, query_id=query_id,
                    session_name=resolved.scope_id, content=text.strip(),
                )
                receipt = await settings.new_client().capture_content(
                    scope_id=resolved.scope_id, source_id=source_id, content=text.strip(),
                    metadata={"integration": "langbot", "schedule_run": session.schedule_run_uuid,
                              "agent_id": session.scheduled_agent_id},
                )
                source = f" Source {receipt.data.get('status', 'unknown')}: {source_id}."
            except Exception:
                source = " Source capture unconfirmed. Do not repeat the memory write."

            return receipt_text + source
        return receipt_text


def _memory_receipt(data: dict[str, Any], scope_id: str) -> str | None:
    entry = data.get("entry")
    if isinstance(entry, dict) and entry.get("citation"):
        return f"Remembered in PowerContext scope {scope_id}. Citation: {entry['citation']}"

    # Atomic Memory returns artifact references, not legacy entry citations.
    records = data.get("records")
    if isinstance(records, list) and records:
        refs = [
            record["artifact"]
            for record in records
            if isinstance(record, dict) and isinstance(record.get("artifact"), dict)
        ]
        if len(refs) == len(records) and all(refs):
            status = "Remembered" if data.get("changed") else "Unchanged"
            return f"{status} in PowerContext scope {scope_id}. Artifacts: {json.dumps(refs)}"
    return None
