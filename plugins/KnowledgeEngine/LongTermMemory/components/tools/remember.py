from __future__ import annotations

import logging
from store.recall import episode_context
from typing import Any

from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.api.entities.builtin.provider import session as provider_session

logger = logging.getLogger(__name__)


class Remember(Tool):
    @staticmethod
    def _preview_text(value: str, max_len: int = 120) -> str:
        text = value.strip().replace("\n", " ")
        if len(text) <= max_len:
            return text
        return f"{text[:max_len]}..."

    async def call(
        self,
        params: dict[str, Any],
        session: provider_session.Session,
        query_id: int,
    ) -> str:
        store = self.plugin.memory_store
        logger.info(
            "[LongTermMemory] remember called: query_id=%s params_keys=%s",
            query_id,
            sorted(params.keys()),
        )
        try:
            session_key, user_key, kb_id, isolation, config = await episode_context(store, session)
        except ValueError as exc:
            return f"Error: {exc}"
        project = isolation == "project"
        bot_uuid = "" if project else session.bot_uuid or ""

        if not kb_id:
            return "Error: no memory knowledge base configured. Create one first."

        embedding_model_uuid = config.get("embedding_model_uuid", "")
        if not embedding_model_uuid:
            return "Error: no embedding model configured in knowledge base."

        content = params.get("content", "")
        if not content:
            return "Error: content is required."

        tags = params.get("tags", [])
        importance = params.get("importance", 2)
        sender_id = f"agent:{session.scheduled_agent_id}" if project else str(session.sender_id or "")
        logger.info(
            "[LongTermMemory] remember storing episode: query_id=%s kb_id=%s user_key=%s sender_id=%s importance=%s tags=%s content_len=%s",
            query_id,
            kb_id,
            user_key,
            sender_id,
            importance,
            tags,
            len(str(content)),
        )

        try:
            episode = await store.add_episode(
                collection_id=kb_id,
                embedding_model_uuid=embedding_model_uuid,
                user_key=user_key,
                content=content,
                tags=tags,
                importance=importance,
                sender_id=sender_id,
                bot_uuid=bot_uuid,
                supersedes=params.get("supersedes"),
                event_at=params.get("event_at", ""),
                valid_from=params.get("valid_from", ""),
                valid_until=params.get("valid_until", ""),
                source_ref=params.get("source_ref", ""),
                claim_type=params.get("claim_type", "unknown"),
            )
        except ValueError as exc:
            return f"Error: {exc}"

        logger.info(
            "[LongTermMemory] remember stored: query_id=%s episode_id=%s user_key=%s content_len=%s",
            query_id,
            episode["id"],
            user_key,
            len(str(content)),
        )
        await store.append_audit_entry(
            scope_key=session_key,
            user_key=user_key,
            operation="remember",
            target_type="episode",
            target_id=episode["id"],
            summary=self._preview_text(str(content)),
            sender_id=sender_id,
            query_id=query_id,
            metadata={
                "kb_id": kb_id,
                "tags": tags,
                "importance": importance,
                "status": episode.get("status", "active"),
                "source_ref": episode.get("source_ref", ""),
                "claim_type": episode.get("claim_type", "unknown"),
            },
        )

        return f"Remembered: {content}"
