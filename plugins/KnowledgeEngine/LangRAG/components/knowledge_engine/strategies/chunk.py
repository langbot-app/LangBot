"""Default flat chunking strategy — preserves the original LangRAG behavior."""

from __future__ import annotations

from collections.abc import AsyncGenerator

from .base import IndexStrategy
from components.offload import BoundedOffload
from ..chunker import changed_chunks, chunk_text, chunk_sections, DEFAULT_CHUNK_SIZE, configured_overlap


class ChunkStrategy(IndexStrategy):
    """Simple fixed-size chunking with overlap.

    Each chunk is independently embedded and stored.  This is the original
    behaviour of LangRAG prior to strategy modularisation.

    When *sections* are provided (from an external parser), uses
    section-aware chunking that preserves heading/page metadata.
    """

    def __init__(self, previous_chunks: list | None = None):
        self.previous_chunks = previous_chunks
        self.reused_chunks: list[list[int]] = []

    async def build_chunks_and_metadata(
        self,
        text: str,
        doc_id: str,
        filename: str,
        creation_settings: dict,
        plugin=None,
        *,
        sections: list | None = None,
        doc_metadata: dict | None = None,
    ) -> AsyncGenerator[tuple[list[str], list[str], list[dict]], None]:
        chunk_size = creation_settings.get("chunk_size") or DEFAULT_CHUNK_SIZE
        overlap = configured_overlap(creation_settings)
        doc_fields = self._build_doc_meta_fields(doc_metadata)
        offload = getattr(plugin, "offload", None) or BoundedOffload()

        if sections:
            # Section-aware path
            s_chunks = await offload.run(chunk_sections, sections, chunk_size, overlap)
            chunks_text: list[str] = []
            ids: list[str] = []
            metadatas: list[dict] = []
            for i, sc in enumerate(s_chunks):
                chunks_text.append(sc.text)
                ids.append(f"{doc_id}_{i}")
                meta = {
                    "file_id": doc_id,
                    "document_id": doc_id,
                    "document_name": filename,
                    "chunk_index": i,
                    "text": sc.text,
                    "index_type": "chunk",
                    "heading": sc.heading,
                    "level": sc.level,
                    "page": sc.page,
                    "heading_path": sc.heading_path,
                    "has_table": sc.has_table,
                    "section_index": sc.section_index,
                }
                meta.update(doc_fields)
                metadatas.append(meta)

            yield chunks_text, ids, metadatas
        else:
            if self.previous_chunks is None:
                chunks = await offload.run(chunk_text, text, chunk_size, overlap)
                indexed = enumerate(chunks)
            else:
                indexed, self.reused_chunks = await offload.run(
                    changed_chunks, text, chunk_size, overlap, self.previous_chunks
                )
                chunks = [chunk for _, chunk in indexed]
            ids = []
            metadatas = []
            for i, chunk in indexed:
                ids.append(f"{doc_id}_{i}")
                meta = {
                    "file_id": doc_id,
                    "document_id": doc_id,
                    "document_name": filename,
                    "chunk_index": i,
                    "text": chunk,
                    "index_type": "chunk",
                }
                meta.update(doc_fields)
                metadatas.append(meta)

            yield chunks, ids, metadatas
