import asyncio
import logging
import re
from collections.abc import Awaitable, Iterable
from copy import copy
from components.shared_state import SerialState

from langbot_plugin.api.definition.components.knowledge_engine import (
    KnowledgeEngine,
    KnowledgeEngineCapability,
)
from langbot_plugin.api.entities.builtin.rag import (
    IngestionContext,
    IngestionResult,
    RetrievalContext,
    RetrievalResponse,
    RetrievalResultEntry,
    DocumentStatus,
    SearchType,
)

from .parser import FileParser
from .utils import config_bool
from .query_rewrite import expand_query_keywords, retrieve_with_rewrite, search_with_fallback
from .rerank import llm_rerank, model_rerank
from .strategies import ChunkStrategy, get_strategy
from components.observability.telemetry import add_stage_duration, hash_text, telemetry

logger = logging.getLogger(__name__)

# Batch size for embedding API calls.
# Larger batches = fewer round-trips.  Keep under ~64 to avoid IPC response
# timeouts.
EMBEDDING_BATCH_SIZE = 32
PARSED_TEXT_LIMIT_BYTES = 4 * 1024 * 1024

# Keep complete Markdown for the caller. Search and embedding inputs should
# contain only captions, never image destinations or inline binary payloads.
_IMAGE_LINK = re.compile(r'!\[((?:\\.|[^\]\\\n]){0,1024})\]\([ \t]*(?:<[^>\n]*>|[^\s)]*)(?:[ \t]+"[^"\n]*")?[ \t]*\)')
_IMAGE_SOURCE = re.compile(r'data:image/[\w.+-]+;base64,[a-z0-9+/=]+|kb-image:art_[0-9a-f]{32}', re.I)


def _index_text(text: str) -> str:
    if not text:
        return text
    if '![' in text:
        text = _IMAGE_LINK.sub(r'\1', text)
    return _IMAGE_SOURCE.sub('', text)


def _index_section(section):
    cleaned = copy(section)
    cleaned.content = _index_text(section.content)
    if getattr(section, 'heading', None):
        cleaned.heading = _index_text(section.heading)
    return cleaned


def _validate_parsed_text_budget(parts: Iterable[str]) -> None:
    """Bound aggregate UTF-8 content before strategy work, without joining it."""
    total_bytes = 0
    for text in parts:
        # Encode bounded slices so even a rejected input cannot require a
        # second, arbitrarily large allocation just to measure its byte size.
        for offset in range(0, len(text), 64 * 1024):
            total_bytes += len(text[offset:offset + 64 * 1024].encode("utf-8"))
            if total_bytes > PARSED_TEXT_LIMIT_BYTES:
                raise ValueError("Parsed text exceeds the 4 MiB UTF-8 byte limit")


def _query_log_ref(query: str | None) -> str:
    """Return a privacy-preserving query reference for logs."""
    return f"hash={hash_text(query)}, length={len(query or '')}"


def _resolve_retrieval_settings(retrieval_settings: dict) -> dict:
    """Apply preset defaults while preserving explicit non-default user overrides."""
    resolved = dict(retrieval_settings or {})
    preset = resolved.get("retrieval_preset", "custom")
    if preset not in ("balanced", "high_precision"):
        return resolved

    search_type = resolved.get("search_type")
    if not search_type or search_type == "vector":
        resolved["search_type"] = "auto"
    if not resolved.get("top_k") or resolved.get("top_k") == 5:
        resolved["top_k"] = 8
    if not resolved.get("context_window"):
        resolved["context_window"] = 1

    if preset == "high_precision":
        rerank_mode = resolved.get("rerank", "off")
        if rerank_mode in ("off", "", None):
            if resolved.get("rerank_model_uuid"):
                resolved["rerank"] = "rerank_model"
            elif resolved.get("rerank_llm_model_uuid"):
                resolved["rerank"] = "llm"
    return resolved


def _trace_spans(trace_id: str, stage_durations: dict[str, float]) -> list[dict]:
    """Build LangRAG-local spans from recorded stage timings."""
    return [
        {
            "trace_id": trace_id,
            "span_id": f"{trace_id}:{stage}",
            "name": stage,
            "kind": "langrag.stage",
            "status": "failed" if stage.endswith("_failed") else "completed",
            "duration_ms": duration,
        }
        for stage, duration in stage_durations.items()
    ]


class LangRAG(KnowledgeEngine):
    """Ingest and retrieve chunks through the Host, with optional embeddings."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._state = SerialState()

    async def initialize(self) -> None:
        await super().initialize()
        # The runtime dispatches installation revocation to the plugin instance,
        # which holds no back-reference to its components; hand it this
        # component's state so the revocation hook can drop per-binding locks and
        # fences. Without the hook (langbot-plugin 0.7.4) this attribute is simply
        # never read.
        plugin = getattr(self, 'plugin', None)
        if plugin is not None:
            plugin.knowledge_engine_serial_state = self._state

    @classmethod
    def get_capabilities(cls) -> list[str]:
        """Declare supported capabilities."""
        return [
            KnowledgeEngineCapability.DOC_INGESTION,
            KnowledgeEngineCapability.DOC_PARSING,
            "parsed_markdown",
        ]

    # ========== Lifecycle Hooks ==========

    async def on_knowledge_base_create(self, kb_id: str, config: dict) -> None:
        logger.info(f"Knowledge base created: {kb_id}")

    async def on_knowledge_base_delete(self, kb_id: str) -> None:
        logger.info(f"Knowledge base deleted: {kb_id}")
        # Deleting a knowledge base resolves its pending ambiguity, so this is the
        # operator path out of a fence; a fresh knowledge base starts unfenced.
        await self._state.clear_fence(self.plugin, kb_id)

    # ========== Helpers ==========

    async def _upsert_batch(
        self,
        collection_id: str,
        embedding_model_uuid: str,
        texts: list[str],
        ids: list[str],
        metas: list[dict],
        trace_id: str | None = None,
        parent_stage_durations: dict[str, float] | None = None,
        staged: bool = False,
    ) -> int:
        """Store one batch and return the number of chunks acknowledged by the Host."""

        async def upsert(vectors: list[list[float]] | None) -> None:
            await self._state.mutate(
                self.plugin,
                collection_id,
                lambda: self.plugin.vector_upsert(
                    collection_id=collection_id,
                    vectors=vectors,
                    ids=ids,
                    metadata=metas,
                    documents=texts,
                ),
                'Host vector_upsert outcome unknown',
                isolated=staged,
            )

        telemetry = self.plugin.telemetry
        started_at = telemetry.start_timer()
        if not embedding_model_uuid:
            try:
                await upsert(None)
                return len(texts)
            finally:
                if parent_stage_durations is not None:
                    add_stage_duration(parent_stage_durations, "text_upsert", telemetry.elapsed_ms(started_at))

        status = "failed"
        error = None
        vectors_stored = 0
        stage_durations: dict[str, float] = {}
        try:
            stage_started = telemetry.start_timer()
            vectors = await self.plugin.invoke_embedding(embedding_model_uuid, texts)
            add_stage_duration(
                stage_durations,
                "embedding",
                telemetry.elapsed_ms(stage_started),
            )
            if parent_stage_durations is not None:
                add_stage_duration(
                    parent_stage_durations,
                    "embedding",
                    stage_durations["embedding"],
                )
            stage_started = telemetry.start_timer()
            await upsert(vectors)
            add_stage_duration(
                stage_durations,
                "vector_upsert",
                telemetry.elapsed_ms(stage_started),
            )
            if parent_stage_durations is not None:
                add_stage_duration(
                    parent_stage_durations,
                    "vector_upsert",
                    stage_durations["vector_upsert"],
                )
            vectors_stored = len(texts)
            status = "completed"
            return vectors_stored
        except Exception as e:
            error = e
            raise
        finally:
            await self._record_diagnostic(
                "record_embedding_batch",
                telemetry.record_embedding_batch(
                    collection_id=collection_id,
                    ids=ids,
                    metas=metas,
                    texts=texts,
                    status=status,
                    duration_ms=telemetry.elapsed_ms(started_at),
                    vectors_stored=vectors_stored,
                    stage_durations_ms=stage_durations,
                    trace_id=trace_id,
                    error=error,
                ),
            )

    @staticmethod
    async def _record_diagnostic(label: str, awaitable: Awaitable[None]) -> None:
        """Record one diagnostic best effort.

        Telemetry is observability, never a precondition: a fenced or unreachable
        telemetry state must not fail the operation it describes, and it must not
        replace the error the caller is about to see.
        """
        try:
            await awaitable
        except Exception:
            logger.warning("LangRAG telemetry %s failed", label, exc_info=True)

    @staticmethod
    def _metadata_int(value) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        return None

    @staticmethod
    def _neighbor_id(meta: dict, offset: int) -> str | None:
        """Build the vector ID for an adjacent retrieval unit.

        The three index strategies use different vector ID schemes.  Context
        expansion only needs one representative vector per adjacent unit
        because the stored metadata ``text`` field carries the display context.
        """
        doc_id = meta.get("index_generation") or meta.get("document_id", "")
        index_type = meta.get("index_type", "chunk")

        if index_type == "parent_child":
            parent_idx = LangRAG._metadata_int(meta.get("parent_index"))
            if doc_id and parent_idx is not None and parent_idx + offset >= 0:
                return f"{doc_id}_p{parent_idx + offset}_c0"
            return None

        if index_type == "qa":
            chunk_idx = LangRAG._metadata_int(meta.get("chunk_index"))
            if doc_id and chunk_idx is not None and chunk_idx + offset >= 0:
                return f"{doc_id}_{chunk_idx + offset}_qa0"
            return None

        chunk_idx = LangRAG._metadata_int(meta.get("chunk_index"))
        if doc_id and chunk_idx is not None and chunk_idx + offset >= 0:
            return f"{doc_id}_{chunk_idx + offset}"
        return None

    async def _fetch_adjacent_via_vector_list(
        self,
        results: list[dict],
        collection_id: str,
        window: int,
    ) -> list[dict]:
        """Fallback lookup using SDK ``vector_list`` when ``vector_get_by_ids`` is absent."""
        vector_list = getattr(self.plugin, "vector_list", None)
        if not callable(vector_list):
            return []

        groups: dict[tuple[str, str], dict[str, int]] = {}
        for res in results:
            meta = res.get("metadata", {})
            doc_id = meta.get("document_id") or meta.get("file_id") or ""
            if not doc_id:
                continue
            index_type = meta.get("index_type", "chunk")
            idx_field = "parent_index" if index_type == "parent_child" else "chunk_index"
            base_idx = self._metadata_int(meta.get(idx_field))
            if base_idx is None:
                continue
            for offset in range(-window, window + 1):
                if offset and (neighbor := self._neighbor_id(meta, offset)):
                    groups.setdefault((str(doc_id), idx_field), {})[neighbor] = base_idx + offset

        if not groups:
            return []

        semaphore = asyncio.Semaphore(4)

        async def _fetch_group(doc_id: str, idx_field: str, targets: dict[str, int]) -> list[dict]:
            async with semaphore:
                indices = sorted(set(targets.values()))
                # Keep file_id at the top level for stores that drop unsupported fields.
                filters = {"file_id": doc_id, idx_field: {"$in": indices}}
                limit = max(len(indices) * 4, 20)
                offset = 0
                found = {}
                seen = set()
                while len(found) < len(targets):
                    try:
                        resp = await vector_list(
                            collection_id=collection_id, filters=filters, limit=limit, offset=offset
                        )
                    except Exception:
                        if offset:
                            logger.debug("Keeping partial context after a page lookup failed", exc_info=True)
                            break
                        if idx_field not in filters:
                            raise
                        filters = {"file_id": doc_id}
                        limit = max(indices[-1] + 10, 100)
                        continue

                    items = resp.get("items", []) if isinstance(resp, dict) else (resp or [])
                    total = resp.get("total", -1) if isinstance(resp, dict) else -1
                    # Many children or QA pairs can fill a page without yielding a target.
                    previous_count = len(seen)
                    for item in items:
                        if isinstance(item, dict) and (item_id := item.get("id")):
                            seen.add(item_id)
                            if item_id in targets:
                                found[item_id] = item
                    if len(seen) == previous_count:
                        break
                    offset += len(items)
                    if offset >= total >= 0 or (total < 0 and len(items) < limit):
                        break
                return list(found.values())

        batches = await asyncio.gather(
            *(_fetch_group(doc_id, idx_field, targets) for (doc_id, idx_field), targets in groups.items())
        )
        return [item for batch in batches for item in batch]

    async def _expand_context(
        self,
        results: list[dict],
        collection_id: str,
        window: int,
    ) -> None:
        """Expand each result with adjacent chunks from the same document.

        For each hit, looks up adjacent retrieval units from the same document
        and appends their text to the result's metadata as
        ``context_before`` and ``context_after``.

        Uses ``vector_get_by_ids`` when provided, and otherwise falls back to
        SDK ``vector_list`` filtered by ``file_id`` and chunk/parent index.
        """
        get_by_ids = getattr(self.plugin, "vector_get_by_ids", None)
        vector_list = getattr(self.plugin, "vector_list", None)
        if not callable(get_by_ids) and not callable(vector_list):
            return

        if callable(get_by_ids):
            ids_to_fetch = {
                neighbor
                for res in results
                for offset in range(-window, window + 1)
                if offset and (neighbor := self._neighbor_id(res.get("metadata", {}), offset))
            }
            if not ids_to_fetch:
                return
            adjacent = await get_by_ids(
                collection_id=collection_id, ids=list(ids_to_fetch)
            )
        else:
            adjacent = await self._fetch_adjacent_via_vector_list(results, collection_id, window)
        # Build lookup: id → text
        adj_map: dict[str, str] = {}
        for item in adjacent:
            item_id = item.get("id", "")
            item_text = (item.get("metadata") or {}).get("text") or item.get("document") or ""
            if item_id and item_text:
                adj_map[item_id] = item_text

        # Attach context to results
        for res in results:
            meta = res.get("metadata", {})
            before_parts = []
            after_parts = []
            for offset in range(1, window + 1):
                before_id = self._neighbor_id(meta, -offset)
                after_id = self._neighbor_id(meta, offset)
                if before_id in adj_map:
                    before_parts.insert(0, adj_map[before_id])
                if after_id in adj_map:
                    after_parts.append(adj_map[after_id])
            if before_parts:
                meta["context_before"] = "\n".join(before_parts)
            if after_parts:
                meta["context_after"] = "\n".join(after_parts)

    @staticmethod
    async def _timed_batches(generator, stage_durations: dict[str, float]):
        """Yield strategy batches while accumulating generator runtime."""
        iterator = generator.__aiter__()
        while True:
            stage_started = telemetry.start_timer()
            try:
                batch = await iterator.__anext__()
            except StopAsyncIteration:
                break
            else:
                add_stage_duration(
                    stage_durations,
                    "chunking",
                    telemetry.elapsed_ms(stage_started),
                )
                yield batch

    # ========== Core Methods ==========

    async def ingest(self, context: IngestionContext) -> IngestionResult:
        metadata = context.file_object.metadata
        staged = (
            (getattr(metadata, "extra", None) or {}).get("staged_index") is True
            and metadata.document_id.startswith("edit:")
        )
        return await self._state.run(
            self.plugin,
            context.get_collection_id(),
            lambda: self._ingest(context, staged),
            allow_fenced=staged,
        )

    def _vision_callback(self, settings: dict):
        """Use only this KB's settings (including any inherited by Core)."""
        if not config_bool(settings.get("enable_vision")):
            return None
        model = (settings.get("vision_llm_model_uuid") or "").strip()
        if not model:
            return None

        async def invoke_vision(image_b64: str, prompt: str) -> str:
            from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message

            content = [ContentElement.from_image_base64(image_b64), ContentElement.from_text(prompt)]
            response = await self.plugin.invoke_llm(model, [Message(role="user", content=content)], timeout=60)
            if isinstance(response.content, str):
                return response.content
            return "".join(e.text for e in response.content if e.type == "text" and e.text)

        return invoke_vision

    async def _parse_upload(self, context, invoke_vision, stage_durations):
        telemetry = self.plugin.telemetry
        file = context.file_object
        started = telemetry.start_timer()
        try:
            content = await self.plugin.get_knowledge_file_stream(file.storage_path)
        except Exception as exc:
            raise ValueError(f"Could not read file: {exc}") from exc
        finally:
            add_stage_duration(stage_durations, "file_read", telemetry.elapsed_ms(started))

        started = telemetry.start_timer()
        try:
            return await FileParser(self.plugin.offload).parse_document(
                content,
                file.metadata.filename,
                mime_type=getattr(file.metadata, "mime_type", "") or "",
                invoke_vision=invoke_vision,
                docx_image_refs=(getattr(file.metadata, "extra", {}) or {}).get("docx_image_refs"),
                prepared_markdown=context.parsed_content.text if context.parsed_content is not None else None,
            )
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Failed to parse file {file.metadata.filename}: {exc}") from exc
        finally:
            add_stage_duration(stage_durations, "parser_internal", telemetry.elapsed_ms(started))

    async def _ingest(self, context: IngestionContext, staged: bool) -> IngestionResult:
        """Parse and store chunks progressively, embedding batches only when configured."""
        telemetry = self.plugin.telemetry
        started_at = telemetry.start_timer()
        trace_id = telemetry.new_trace_id("ingest")
        stage_durations: dict[str, float] = {}
        doc_id = context.file_object.metadata.document_id
        filename = context.file_object.metadata.filename
        file_size = getattr(context.file_object.metadata, "file_size", None)
        metadata_extra = getattr(context.file_object.metadata, "extra", {}) or {}
        collection_id = context.get_collection_id()
        index_type = context.creation_settings.get("index_type") or "chunk"
        telemetry_status = DocumentStatus.FAILED
        telemetry_error = None
        telemetry_chunks_created = 0
        telemetry_text_length = None
        telemetry_content_hash = None
        telemetry_sections_count = None
        parser_source = None
        correlation = telemetry.correlation_summary(
            context.creation_settings,
            metadata_extra,
            trace_id=trace_id,
        )

        logger.info(
            f"Ingesting file: {filename} (doc={doc_id}) into collection: {collection_id}"
        )

        doc_metadata = None
        try:
            # Old Hosts and document edits supply the complete source. Only an
            # initial upload may request a second pass over a scoped original.
            parsed = context.parsed_content
            invoke_vision = self._vision_callback(context.creation_settings)
            enrich = (
                parsed is not None
                and metadata_extra.get("enrich_document_images") is True
                and metadata_extra.get("return_markdown") is True
                and "kb-image:art_" in parsed.text
                and (
                    filename.lower().endswith(".pdf")
                    or (invoke_vision is not None and filename.lower().endswith((".md", ".markdown")))
                )
            )
            parser_source = "preparsed" if parsed is not None else "internal"
            if parsed is None or enrich:
                try:
                    parsed = await self._parse_upload(context, invoke_vision, stage_durations)
                    parser_source = "internal"
                except ValueError as exc:
                    if not enrich:
                        raise
                    # Host-extracted text and image links remain usable even
                    # when optional layout processing cannot read the original.
                    logger.warning("Keeping Host image references after %s", type(exc).__name__)
                    enrich = False

            text_content = parsed.text
            sections = parsed.sections
            telemetry_sections_count = len(sections) if sections else 0
            doc_metadata = parsed.metadata
            if doc_metadata:
                correlation.update(telemetry.correlation_summary(doc_metadata, trace_id=trace_id))

            # Bound both representations independently: strategies consume the
            # sections when present, not necessarily the parser's flat text.
            _validate_parsed_text_budget((text_content or "",))
            if sections:
                _validate_parsed_text_budget(section.content for section in sections)
            telemetry_text_length = len(text_content) if text_content else 0
            telemetry_content_hash = hash_text(text_content)

            # Return the parser output before chunking. Overlapping chunks cannot reconstruct it.
            source = (
                {"markdown": text_content}
                if metadata_extra.get("return_markdown") and text_content is not None
                else {}
            )
            if enrich or (
                source and context.parsed_content is None and filename.lower().endswith(".docx")
                and metadata_extra.get("docx_image_refs")
            ):
                source["enriched_document_images"] = True
            # Preserve the legacy Markdown search text while keeping the source
            # above intact. Illustrated pages need their original text anchors.
            if (
                text_content and not sections and not metadata_extra.get("parse_only")
                and filename.lower().endswith((".md", ".markdown")) and "![" not in text_content
            ):
                text_content = await FileParser(self.plugin.offload).markdown_index_text(text_content)
                _validate_parsed_text_budget((text_content,))

            # A document containing only illustrations needs a searchable title.
            images_only = bool(text_content and '![' in text_content and not _IMAGE_LINK.sub('', text_content).strip())
            text_content = _index_text(text_content)
            if images_only:
                text_content = (filename + '\n' + text_content).strip()
                sections = None
            if sections:
                sections = [_index_section(section) for section in sections]
            previous = metadata_extra.get("previous_chunks")
            incremental = (
                staged
                and index_type == "chunk"
                and not parsed.sections
                and isinstance(previous, list)
                and len(previous) <= 16_384
                and not metadata_extra.get("parse_only")
            )
            if metadata_extra.get("parse_only") or not text_content:
                if incremental:
                    source["reused_chunks"] = []
                telemetry_status = DocumentStatus.COMPLETED
                return IngestionResult(
                    document_id=doc_id,
                    status=DocumentStatus.COMPLETED,
                    chunks_created=0,
                    metadata=source,
                )

            # 3. Build chunks via strategy (async generator)
            strategy = ChunkStrategy(previous) if incremental else get_strategy(index_type)
            embedding_model_uuid = (context.creation_settings.get("embedding_model_uuid") or "").strip()
            logger.info(f"Strategy: {index_type} ({strategy.__class__.__name__})")

            # 4. Progressive ingest: consume generator → accumulate → embed+upsert
            #    when a full batch is ready.  Embedding happens between generator
            #    yields (sequential, not concurrent) to avoid IPC timeout issues.
            pending_texts: list[str] = []
            pending_ids: list[str] = []
            pending_metas: list[dict] = []
            total_stored = 0

            async for (
                batch_texts,
                batch_ids,
                batch_metas,
            ) in self._timed_batches(
                strategy.build_chunks_and_metadata(
                    text_content,
                    doc_id,
                    filename,
                    context.creation_settings,
                    plugin=self.plugin,
                    sections=sections,
                    doc_metadata=doc_metadata,
                ),
                stage_durations,
            ):
                pending_texts.extend(batch_texts)
                pending_ids.extend(batch_ids)
                pending_metas.extend(batch_metas)

                # Flush full batches immediately
                while len(pending_texts) >= EMBEDDING_BATCH_SIZE:
                    t = pending_texts[:EMBEDDING_BATCH_SIZE]
                    i = pending_ids[:EMBEDDING_BATCH_SIZE]
                    m = pending_metas[:EMBEDDING_BATCH_SIZE]
                    pending_texts = pending_texts[EMBEDDING_BATCH_SIZE:]
                    pending_ids = pending_ids[EMBEDDING_BATCH_SIZE:]
                    pending_metas = pending_metas[EMBEDDING_BATCH_SIZE:]
                    total_stored += await self._upsert_batch(
                        collection_id,
                        embedding_model_uuid,
                        t,
                        i,
                        m,
                        trace_id=trace_id,
                        parent_stage_durations=stage_durations,
                        staged=staged,
                    )
                    telemetry_chunks_created = total_stored

            # Flush remaining
            if pending_texts:
                total_stored += await self._upsert_batch(
                    collection_id,
                    embedding_model_uuid,
                    pending_texts,
                    pending_ids,
                    pending_metas,
                    trace_id=trace_id,
                    parent_stage_durations=stage_durations,
                    staged=staged,
                )
                telemetry_chunks_created = total_stored

            if incremental:
                source["reused_chunks"] = strategy.reused_chunks
                total_stored += sum(count for _, _, count in strategy.reused_chunks)
            if total_stored:
                unit = "Q&A pairs" if index_type == "qa" else "chunks"
                logger.info(f"Ingestion complete: {total_stored} {unit} stored")

            telemetry_status = DocumentStatus.COMPLETED
            telemetry_chunks_created = total_stored
            return IngestionResult(
                document_id=doc_id,
                status=DocumentStatus.COMPLETED,
                chunks_created=total_stored,
                metadata=source,
            )

        except Exception as e:
            telemetry_error = e
            telemetry_status = DocumentStatus.FAILED
            logger.error(f"Ingestion failed for {filename}: {e}")
            return IngestionResult(
                document_id=doc_id,
                status=DocumentStatus.FAILED,
                error_message=str(e),
            )
        finally:
            await self._record_diagnostic(
                "record_ingest",
                telemetry.record_ingest(
                    document_id=doc_id,
                    filename=filename,
                    collection_id=collection_id,
                    status=telemetry_status,
                    duration_ms=telemetry.elapsed_ms(started_at),
                    index_type=index_type,
                    chunks_created=telemetry_chunks_created,
                    file_size=file_size,
                    text_length=telemetry_text_length,
                    content_hash=telemetry_content_hash,
                    sections_count=telemetry_sections_count,
                    settings=context.creation_settings,
                    stage_durations_ms=stage_durations,
                    parser_source=parser_source,
                    parser_metadata=doc_metadata,
                    knowledge_base_id=context.knowledge_base_id,
                    trace_id=trace_id,
                    correlation=correlation,
                    error=telemetry_error,
                ),
            )

    async def retrieve(self, context: RetrievalContext) -> RetrievalResponse:
        """Retrieve relevant content with support for vector, full-text, and hybrid search."""
        telemetry = self.plugin.telemetry
        started_at = telemetry.start_timer()
        trace_id = telemetry.new_trace_id("retrieval")
        stage_durations: dict[str, float] = {}
        search_modes: set[str] = set()
        query = context.query
        effective_settings = _resolve_retrieval_settings(context.retrieval_settings)
        embedding_model_uuid = (context.creation_settings.get("embedding_model_uuid") or "").strip()
        if not embedding_model_uuid:
            # Presets and per-query overrides cannot enable vectors on a text-only index.
            effective_settings["search_type"] = SearchType.FULL_TEXT
            effective_settings.pop("vector_weight", None)
        top_k = effective_settings.get("top_k", 5)
        collection_id = context.get_collection_id()
        search_type = effective_settings.get("search_type", SearchType.VECTOR)
        raw_count = None
        result_count = None
        fetch_k = None
        reranked = False
        telemetry_status = "failed"
        telemetry_error = None
        reference_count = None
        heading_count = None
        context_expanded_count = None
        distance_min = None
        distance_avg = None
        distance_max = None
        correlation = telemetry.correlation_summary(
            context.filters,
            context.creation_settings,
            effective_settings,
            trace_id=trace_id,
        )

        try:
            # Read hybrid fusion weight (YAML default 0.7; vdb fallback handles None)
            vector_weight = float(effective_settings.get("vector_weight", 0.7)) if embedding_model_uuid else None

            # Determine strategy for post-processing
            index_type = context.creation_settings.get("index_type") or "chunk"
            strategy = get_strategy(index_type)
            logger.info(
                f"Retrieve: strategy={index_type}, top_k={top_k}, "
                f"query_rewrite={effective_settings.get('query_rewrite', 'off')}, "
                f"query_ref=({_query_log_ref(query)})"
            )
            logger.info(
                f"Retrieve search config: search_type={search_type}, "
                f"vector_weight={vector_weight}"
            )

            rerank_mode = effective_settings.get("rerank", "off")
            rerank_llm = effective_settings.get("rerank_llm_model_uuid", "")
            rerank_model = effective_settings.get("rerank_model_uuid", "")
            rerank_enabled = (
                rerank_mode == "llm"
                and bool(rerank_llm)
            ) or (
                rerank_mode in ("rerank_model", "model")
                and bool(rerank_model)
            )

            # For parent_child/qa, over-fetch to allow dedup to still yield top_k.
            # When reranking is enabled, keep a larger candidate pool for rerankers.
            if index_type in ("parent_child", "qa") or rerank_enabled:
                fetch_k = top_k * 3
            else:
                fetch_k = top_k

            # Check query rewrite settings
            query_rewrite = effective_settings.get("query_rewrite", "off")
            rewrite_llm = effective_settings.get("rewrite_llm_model_uuid", "")

            if query_rewrite not in ("off", "keywords") and rewrite_llm:
                logger.info(f"Query rewrite enabled: strategy={query_rewrite}")
                stage_started = telemetry.start_timer()
                results = await retrieve_with_rewrite(
                    plugin=self.plugin,
                    query=query,
                    query_rewrite=query_rewrite,
                    rewrite_llm=rewrite_llm,
                    collection_id=collection_id,
                    embedding_model_uuid=embedding_model_uuid,
                    fetch_k=fetch_k,
                    filters=context.filters or None,
                    search_type=search_type,
                    vector_weight=vector_weight,
                    stage_durations=stage_durations,
                    search_modes=search_modes,
                )
                add_stage_duration(
                    stage_durations,
                    f"rewrite_{query_rewrite}",
                    telemetry.elapsed_ms(stage_started),
                )
            else:
                # Hybrid search embeds the original question and expands only its lexical query.
                query_text = query
                if query_rewrite == "keywords" and search_type != SearchType.VECTOR:
                    query_text = await expand_query_keywords(self.plugin, rewrite_llm, query, stage_durations)
                query_vector: list[float] = []
                if search_type != SearchType.FULL_TEXT:
                    stage_started = telemetry.start_timer()
                    query_vectors = await self.plugin.invoke_embedding(
                        embedding_model_uuid, [query]
                    )
                    query_vector = query_vectors[0]
                    add_stage_duration(
                        stage_durations,
                        "query_embedding",
                        telemetry.elapsed_ms(stage_started),
                    )

                results = await search_with_fallback(
                    self.plugin,
                    search_type,
                    stage_durations=stage_durations,
                    search_modes=search_modes,
                    collection_id=collection_id,
                    query_vector=query_vector,
                    top_k=fetch_k,
                    filters=context.filters or None,
                    query_text=query_text,
                    vector_weight=vector_weight,
                )

            # Post-process (strategy may deduplicate). If reranking is enabled,
            # preserve the over-fetched pool and let the reranker apply top_k.
            raw_count = len(results)
            postprocess_k = fetch_k if rerank_enabled else top_k
            stage_started = telemetry.start_timer()
            results = strategy.postprocess_results(results, postprocess_k)
            add_stage_duration(
                stage_durations,
                "postprocess",
                telemetry.elapsed_ms(stage_started),
            )
            logger.info(
                f"Retrieve post-process: {raw_count} raw → {len(results)} after dedup "
                f"(fetch_k={fetch_k}, postprocess_k={postprocess_k})"
            )

            if rerank_mode in ("rerank_model", "model") and rerank_model:
                logger.info("[Rerank] Host rerank model enabled")
                stage_started = telemetry.start_timer()
                results = await model_rerank(
                    plugin=self.plugin,
                    rerank_model_uuid=rerank_model,
                    query=query,
                    results=results,
                    top_k=top_k,
                )
                add_stage_duration(
                    stage_durations,
                    "rerank_model",
                    telemetry.elapsed_ms(stage_started),
                )
                reranked = True
            elif rerank_mode == "llm" and rerank_llm:
                logger.info("[Rerank] LLM reranking enabled")
                stage_started = telemetry.start_timer()
                results = await llm_rerank(
                    plugin=self.plugin,
                    llm_uuid=rerank_llm,
                    query=query,
                    results=results,
                    top_k=top_k,
                )
                add_stage_duration(
                    stage_durations,
                    "rerank_llm",
                    telemetry.elapsed_ms(stage_started),
                )
                reranked = True

            # C1: Heading hit weighting — boost results whose heading_path
            # contains query keywords.  Skipped when LLM reranking is active
            # because the LLM already understands heading relevance.
            if not reranked:
                stage_started = telemetry.start_timer()
                query_keywords = [w for w in query.lower().split() if len(w) >= 2]
                if query_keywords:
                    for res in results:
                        heading_path = (
                            res.get("metadata", {}).get("heading_path", "") or ""
                        ).lower()
                        if not heading_path:
                            continue
                        distance = res.get("distance")
                        if distance is not None and isinstance(distance, (int, float)):
                            for kw in query_keywords:
                                if kw in heading_path:
                                    distance *= 0.9
                            res["distance"] = distance
                    # Re-sort by distance (lower is better) after weighting
                    results.sort(
                        key=lambda r: (
                            r.get("distance")
                            if isinstance(r.get("distance"), (int, float))
                            else float("inf")
                        )
                    )
                add_stage_duration(
                    stage_durations,
                    "heading_weight",
                    telemetry.elapsed_ms(stage_started),
                )

            # C2: Context window — fetch adjacent chunks from the same document.
            context_window = effective_settings.get("context_window", 0)
            if context_window and context_window > 0:
                try:
                    stage_started = telemetry.start_timer()
                    await self._expand_context(results, collection_id, context_window)
                    add_stage_duration(
                        stage_durations,
                        "context_expansion",
                        telemetry.elapsed_ms(stage_started),
                    )
                except Exception as e:
                    logger.debug("Context window expansion skipped: %s", e)

            # Format results
            stage_started = telemetry.start_timer()
            distances = [
                float(res["distance"])
                for res in results
                if isinstance(res.get("distance"), (int, float))
            ]
            if distances:
                distance_min = round(min(distances), 6)
                distance_avg = round(sum(distances) / len(distances), 6)
                distance_max = round(max(distances), 6)
            entries: list[RetrievalResultEntry] = []
            for res in results:
                meta = res.get("metadata", {})
                content_text = meta.get("text", "")
                context_before = meta.get("context_before", "")
                context_after = meta.get("context_after", "")
                text_parts: list[str] = []
                if context_before:
                    text_parts.append(f"[Previous Context]\n{context_before}")
                if content_text:
                    text_parts.append(content_text)
                if context_after:
                    text_parts.append(f"[Following Context]\n{context_after}")
                rendered_text = "\n\n".join(text_parts)
                raw_score = res.get("score")
                distance = res.get("distance")
                if distance is None and raw_score is not None:
                    # Compatibility with older hosts that incorrectly returned
                    # distance under the score field.
                    distance = raw_score

                doc_name = meta.get("document_name", "")
                page = meta.get("page")
                heading_path = meta.get("heading_path", "")

                # Build structured reference string
                ref_parts = [doc_name]
                if page is not None:
                    ref_parts.append(f"p.{page}")
                if heading_path:
                    ref_parts.append(f'"{heading_path}"')
                reference = "[" + ", ".join(ref_parts) + "]" if ref_parts else ""

                content_entry: dict = {
                    "type": "text",
                    "text": rendered_text,
                    "file_name": doc_name,
                }
                if page is not None:
                    content_entry["page"] = page
                if heading_path:
                    content_entry["heading_path"] = heading_path
                if reference:
                    content_entry["reference"] = reference

                entries.append(
                    RetrievalResultEntry(
                        id=res["id"],
                        content=[content_entry],
                        metadata=meta,
                        score=raw_score,
                        distance=distance,
                    )
                )

            result_count = len(entries)
            reference_count = sum(
                1
                for entry in entries
                for item in entry.content
                if isinstance(item, dict) and item.get("reference")
            )
            heading_count = sum(
                1
                for entry in entries
                for item in entry.content
                if isinstance(item, dict) and item.get("heading_path")
            )
            context_expanded_count = sum(
                1
                for entry in entries
                if entry.metadata.get("context_before")
                or entry.metadata.get("context_after")
            )
            add_stage_duration(
                stage_durations,
                "format_response",
                telemetry.elapsed_ms(stage_started),
            )
            telemetry_status = "completed"
            trace_spans = _trace_spans(trace_id, stage_durations)
            return RetrievalResponse(
                results=entries,
                total_found=len(entries),
                metadata={
                    "trace_id": trace_id,
                    "raw_count": raw_count,
                    "stage_durations_ms": stage_durations,
                    "trace_spans": trace_spans,
                },
            )
        except Exception as e:
            telemetry_error = e
            telemetry_status = "failed"
            raise
        finally:
            if search_modes:
                search_type = next(iter(search_modes)) if len(search_modes) == 1 else "mixed"
            await self._record_diagnostic(
                "record_retrieval",
                telemetry.record_retrieval(
                    query=query,
                    collection_id=collection_id,
                    status=telemetry_status,
                    duration_ms=telemetry.elapsed_ms(started_at),
                    index_type=context.creation_settings.get("index_type") or "chunk",
                    search_type=search_type,
                    top_k=top_k,
                    fetch_k=fetch_k,
                    raw_count=raw_count,
                    result_count=result_count,
                    reference_count=reference_count,
                    heading_count=heading_count,
                    context_expanded_count=context_expanded_count,
                    distance_min=distance_min,
                    distance_avg=distance_avg,
                    distance_max=distance_max,
                    filters=context.filters,
                    creation_settings=context.creation_settings,
                    retrieval_settings=effective_settings,
                    stage_durations_ms=stage_durations,
                    trace_spans=_trace_spans(trace_id, stage_durations),
                    reranked=reranked,
                    knowledge_base_id=context.knowledge_base_id,
                    trace_id=trace_id,
                    correlation=correlation,
                    error=telemetry_error,
                ),
            )

    async def delete_document(self, kb_id: str, document_id: str) -> bool:
        # The Host can retire an immutable generation independently of an old
        # in-place writer. Legacy deletions still require a healthy collection.
        generation = bool(re.fullmatch(r"edit:(?:upload|[0-9a-f]{32}):.+", document_id))
        return await self._state.run(
            self.plugin, kb_id, lambda: self._delete_document(kb_id, document_id, generation), allow_fenced=generation
        )

    async def _delete_document(self, kb_id: str, document_id: str, generation: bool) -> bool:
        telemetry = self.plugin.telemetry
        started_at = telemetry.start_timer()
        trace_id = telemetry.new_trace_id("delete")
        status = "failed"
        error = None
        deleted = None
        count = None
        try:
            result_count = await self._state.mutate(
                self.plugin,
                kb_id,
                lambda: self.plugin.vector_delete(collection_id=kb_id, file_ids=[document_id]),
                'Host vector_delete outcome unknown',
                isolated=generation,
            )
            # The Host answered, but a malformed count does not say what happened
            # to the rows: the vector store's state is unknown, so this knowledge
            # base has to be reconciled before it accepts another mutation.
            if type(result_count) is not int or result_count < 0:
                if not generation:
                    await self._state.fence(self.plugin, kb_id, 'Host vector_delete returned a malformed count')
                raise ValueError("Host vector_delete must return a nonnegative integer count")
            count = result_count
            # An authoritative no-op also confirms absence (empty ingest or retry).
            deleted = True
            status = "completed"
            return deleted
        except Exception as e:
            error = e
            raise
        finally:
            await self._record_diagnostic(
                "record_delete",
                telemetry.record_delete(
                    collection_id=kb_id,
                    document_id=document_id,
                    status=status,
                    duration_ms=telemetry.elapsed_ms(started_at),
                    deleted=deleted,
                    vectors_deleted=count,
                    knowledge_base_id=kb_id,
                    trace_id=trace_id,
                    error=error,
                ),
            )
