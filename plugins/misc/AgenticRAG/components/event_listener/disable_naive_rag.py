from __future__ import annotations

import logging

from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import events, context
from langbot_plugin.api.entities.builtin.provider.message import Message

logger = logging.getLogger(__name__)

RAG_PRIORITY_SYSTEM_PROMPT = """# Knowledge Retrieval Policy

For questions involving facts, policies, rules, procedures, product behavior, configuration, or other domain-specific information, prefer calling the `query_knowledge` tool before answering.

Treat the configured knowledge bases as the primary source of truth for this conversation. Your own pretrained knowledge may be outdated or incomplete for in-scope topics.

Rules:
- If the answer depends on knowledge-base content, call `query_knowledge` instead of relying on memory.
- If you are unsure whether your answer is fully accurate, call `query_knowledge`.
- Start by listing available knowledge bases, then query the most relevant one or ones with a focused query.
- To read more context for a hit, use action="read" with its knowledge base and chunk or document ID. If no hit matches, refine the query.

No automatic knowledge-base retrieval will happen unless you call `query_knowledge`."""


class DisableNaiveRAG(EventListener):
    """Skip automatic search only when the Host offers this query the retrieval tool."""

    def __init__(self):
        super().__init__()

        @self.handler(events.PromptPreProcessing)
        async def on_prompt_preprocess(event_ctx: context.EventContext):
            query_vars = await event_ctx.get_query_vars()
            kb_uuids = query_vars.get("_knowledge_base_uuids")
            if not kb_uuids or query_vars.get("_host_query_knowledge_available") is not True:
                return

            # Explicit list, query and read calls still need the scoped KB selection.
            await event_ctx.set_query_var("_skip_automatic_knowledge_retrieval", True)
            event_ctx.event.default_prompt.append(
                Message(role="system", content=RAG_PRIORITY_SYSTEM_PROMPT)
            )
            logger.info(
                "[AgenticRAG] using tool retrieval: query_id=%s kb_count=%s",
                event_ctx.query_id,
                len(kb_uuids),
            )
