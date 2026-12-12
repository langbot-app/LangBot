"""Installation-level plugin APIs that are also available inside a Runner run.

``LangBotAPIProxy`` methods decorated with ``run_scoped`` are redirected to the
active ``RunnerAPIProxy`` while a run is in progress. The methods below are not
narrowed by the run's frozen resources: like outside a run, they are
authorized by the installation's granted plugin capabilities (``bot.read``,
``config.read``, ``plugin.read``, ``knowledge.read``, ``knowledge.vector`` and
``knowledge.parser``). They delegate to the plain plugin API so the wire
payloads stay identical to non-run calls.
"""

from __future__ import annotations

from typing import Any


class RunnerInstallationAPIMixin:
    # ================= Bots =================

    async def get_bots(self) -> list[dict[str, Any]]:
        """List the Workspace's bots (requires the ``bot.read`` capability)."""
        return await self._api.get_bots()

    async def get_bot_info(self, bot_uuid: str) -> dict[str, Any]:
        """Get one bot (requires the ``bot.read`` capability)."""
        return await self._api.get_bot_info(bot_uuid)

    # ================= Plugin config and catalog =================

    async def get_config_file(self, file_key: str) -> bytes:
        """Read a file uploaded through this plugin's config (``config.read``)."""
        return await self._api.get_config_file(file_key)

    async def list_plugins_manifest(self) -> list[Any]:
        """List installed plugin manifests (``plugin.read``)."""
        return await self._api.list_plugins_manifest()

    async def list_commands(self) -> list[Any]:
        """List registered commands (``plugin.read``)."""
        return await self._api.list_commands()

    # ================= Vector store and knowledge files =================

    async def vector_upsert(
        self,
        collection_id: str,
        vectors: list[list[float]] | None,
        ids: list[str],
        metadata: list[dict[str, Any]] | None = None,
        documents: list[str] | None = None,
    ) -> None:
        """Upsert chunks with optional embeddings into a collection (``knowledge.vector``)."""
        await self._api.vector_upsert(collection_id, vectors, ids, metadata, documents)

    async def vector_search(
        self,
        collection_id: str,
        query_vector: list[float] | None = None,
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
        search_type: str = "vector",
        query_text: str = "",
        vector_weight: float | None = None,
    ) -> list[dict[str, Any]]:
        """Search vectors in a collection (``knowledge.vector``)."""
        return await self._api.vector_search(
            collection_id,
            query_vector,
            top_k,
            filters,
            search_type,
            query_text,
            vector_weight,
        )

    async def vector_delete(
        self,
        collection_id: str,
        file_ids: list[str] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> int:
        """Delete vectors from a collection (``knowledge.vector``)."""
        return await self._api.vector_delete(collection_id, file_ids, filters)

    async def vector_list(
        self,
        collection_id: str,
        filters: dict[str, Any] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List vector records in a collection (``knowledge.vector``)."""
        return await self._api.vector_list(collection_id, filters, limit, offset)

    async def get_knowledge_file_stream(self, storage_path: str) -> bytes:
        """Read an uploaded knowledge file from Host storage (``knowledge.read``)."""
        return await self._api.get_knowledge_file_stream(storage_path)

    # ================= Parsers =================

    async def list_parsers(self, mime_type: str | None = None) -> list[dict[str, Any]]:
        """List available Parser plugins (``knowledge.parser``)."""
        return await self._api.list_parsers(mime_type)

    async def invoke_parser(
        self,
        plugin_author: str,
        plugin_name: str,
        storage_path: str,
        mime_type: str,
        filename: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Parse a stored file with a Parser plugin (``knowledge.parser``)."""
        return await self._api.invoke_parser(
            plugin_author, plugin_name, storage_path, mime_type, filename, metadata
        )
