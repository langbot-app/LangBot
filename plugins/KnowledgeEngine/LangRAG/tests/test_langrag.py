import asyncio
import hashlib
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from docx import Document
import pymupdf as fitz

from benchmarks.sdk_stubs import install_stubs

install_stubs()

from components.knowledge_engine.langrag import LangRAG, PARSED_TEXT_LIMIT_BYTES
from components.observability.installation import InstallationTelemetry
from components.offload import BoundedOffload
from components.shared_state import FENCE_KEY_PREFIX, FenceStateUnavailableError
from benchmarks.state_fixture import attach_installation_state
from langbot_plugin.api.entities.builtin.rag import (
    DocumentStatus,
    FileMetadata,
    FileObject,
    IngestionContext,
    ParseResult,
    RetrievalContext,
    SearchType,
)


class ControllableStoragePlugin:
    """Host storage that can be taken offline, with observable remote calls."""

    def __init__(self):
        self.data = {}
        self.reads_offline = False
        self.embeddings = 0
        self.upserts = []
        self.deletes = []
        self.delete_entered = asyncio.Event()
        self.delete_release = asyncio.Event()
        self.delete_release.set()
        self.offload = BoundedOffload()
        self.telemetry = InstallationTelemetry(self)

    async def get_plugin_storage_keys(self):
        if self.reads_offline:
            raise RuntimeError("fixture fence store offline")
        return list(self.data)

    async def get_plugin_storage(self, key):
        if self.reads_offline:
            raise RuntimeError("fixture fence store offline")
        return self.data[key]

    async def set_plugin_storage(self, key, value):
        self.data[key] = value

    async def invoke_embedding(self, embedding_model_uuid, texts):
        self.embeddings += 1
        return [[float(i)] for i in range(len(texts))]

    async def vector_upsert(self, **kwargs):
        self.upserts.append(kwargs)

    async def vector_delete(self, **kwargs):
        self.deletes.append(kwargs)

        async def commit():
            # A detached Host commit outlives cancellation of the caller.
            self.delete_entered.set()
            await self.delete_release.wait()
            return 0

        return await asyncio.shield(asyncio.create_task(commit()))


def ingest_context(text="external parser text"):
    """One external-parser ingestion for knowledge base ``kb1``."""
    return IngestionContext(
        file_object=FileObject(
            metadata=FileMetadata(
                filename="sample.txt",
                file_size=len(text),
                mime_type="text/plain",
                document_id="doc1",
                knowledge_base_id="kb1",
            ),
            storage_path="/missing/sample.txt",
        ),
        knowledge_base_id="kb1",
        creation_settings={
            "embedding_model_uuid": "emb1",
            "chunk_size": 100,
            "overlap": 0,
        },
        parsed_content=ParseResult(text=text),
    )


async def bound_engine(plugin):
    engine = LangRAG()
    engine.plugin = plugin
    await plugin.telemetry.initialize()
    return engine


def revision_context(previous, text):
    context = ingest_context(text)
    context.creation_settings.update(chunk_size=512, overlap=50)
    context.file_object.metadata.document_id = "edit:new:doc1"
    context.file_object.metadata.extra = {
        "staged_index": True,
        "return_markdown": True,
        "previous_chunks": [[hashlib.sha256(chunk.encode()).hexdigest(), len(chunk)] for chunk in previous],
    }
    return context


class RecordingIngestPlugin:
    def __init__(self):
        self.read_called = False
        self.upserts = []

    async def get_knowledge_file_stream(self, storage_path):
        self.read_called = True
        raise AssertionError("external parser content should skip file reads")

    async def invoke_embedding(self, embedding_model_uuid, texts):
        return [[float(i)] for i, _ in enumerate(texts)]

    async def vector_upsert(self, **kwargs):
        self.upserts.append(kwargs)


class RecordingVectorPlugin:
    def __init__(self, items):
        self.items = items
        self.requested_ids = []

    async def vector_get_by_ids(self, collection_id, ids):
        self.requested_ids = ids
        return [self.items[item_id] for item_id in ids if item_id in self.items]


class RecordingRetrievePlugin:
    def __init__(self):
        self.search_top_k = None
        self.rerank_documents = []
        self.rerank_top_k = None

    async def invoke_embedding(self, embedding_model_uuid, texts):
        return [[0.0] for _ in texts]

    async def vector_search(self, **kwargs):
        self.search_top_k = kwargs["top_k"]
        return [
            {
                "id": f"chunk-{i}",
                "distance": float(i),
                "metadata": {
                    "text": f"candidate {i}",
                    "document_name": "doc.txt",
                    "chunk_index": i,
                    "index_type": "chunk",
                },
            }
            for i in range(kwargs["top_k"])
        ]

    async def invoke_rerank(self, rerank_model_uuid, query, documents, top_k=None):
        self.rerank_documents = list(documents)
        self.rerank_top_k = top_k
        return [
            {"index": 2, "relevance_score": 0.95},
            {"index": 0, "relevance_score": 0.5},
        ]


class LangRAGTests(unittest.IsolatedAsyncioTestCase):
    async def test_illustration_only_document_is_searchable_by_filename(self):
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)
        context = ingest_context("![](kb-image:art_" + "b" * 32 + ")")
        context.file_object.metadata.filename = "Night ferry map.md"
        result = await engine.ingest(context)
        self.assertEqual(result.chunks_created, 1)
        self.assertEqual(plugin.upserts[0]["documents"], ["Night ferry map.md"])

    async def test_image_payloads_never_reach_chunks_or_vectors(self):
        for vector in (True, False):
            plugin = ControllableStoragePlugin()
            engine = await bound_engine(plugin)
            source = ("Gate ![路线图](data:image/png;base64," + "ABCD" * 2000
                      + ") ![地图](kb-image:art_" + "a" * 32 + ") [manual](guide.md)")
            context = ingest_context(source)
            context.file_object.metadata.filename = "pictures.md"
            if not vector:
                del context.creation_settings["embedding_model_uuid"]
            context.file_object.metadata.extra = {"return_markdown": True}
            result = await engine.ingest(context)
            self.assertEqual(result.status, DocumentStatus.COMPLETED)
            self.assertEqual(result.metadata["markdown"], source)
            self.assertEqual(result.chunks_created, 1)
            self.assertEqual(plugin.upserts[0]["documents"], ["Gate 路线图 地图 [manual](guide.md)"])
            self.assertNotIn("ABCD", str(plugin.upserts[0]["metadata"]))
            self.assertNotIn("kb-image:", str(plugin.upserts[0]["metadata"]))

    async def test_ingest_distinguishes_truncated_documents_from_valid_empty_text(self):
        doc = fitz.open()
        doc.new_page(width=240, height=240)
        pdf = io.BytesIO(doc.tobytes())
        doc.close()
        docx = io.BytesIO()
        Document().save(docx)

        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)
        context = ingest_context()
        context.parsed_content = None
        for name, content, valid in [
            ("truncated.pdf", pdf.getvalue()[:12], False),
            ("truncated.docx", docx.getvalue()[:12], False),
            ("blank.pdf", pdf.getvalue(), True),
            ("blank.docx", docx.getvalue(), True),
            ("empty.md", b"", True),
        ]:
            for parse_only in (False, True):
                with self.subTest(filename=name, parse_only=parse_only):
                    context.file_object.metadata.filename = name
                    context.file_object.metadata.extra = {"return_markdown": True, "parse_only": parse_only}
                    plugin.get_knowledge_file_stream = AsyncMock(return_value=content)
                    result = await engine.ingest(context)
                    self.assertEqual(result.document_id, "doc1")
                    self.assertEqual(result.chunks_created, 0)
                    if valid:
                        self.assertEqual(result.status, DocumentStatus.COMPLETED)
                        self.assertEqual(result.metadata["markdown"], "")
                    else:
                        self.assertEqual(result.status, DocumentStatus.FAILED)
                        self.assertIn("parse", result.error_message)
        self.assertEqual(plugin.embeddings, 0)
        self.assertFalse(plugin.upserts)

    async def test_text_only_ingest_search_context_and_delete(self):
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)
        context = ingest_context("星港列车")
        del context.creation_settings["embedding_model_uuid"]
        result = await engine.ingest(context)
        self.assertEqual(result.status, DocumentStatus.COMPLETED)
        self.assertEqual(result.chunks_created, 1)
        (batch,) = plugin.upserts
        self.assertIsNone(batch["vectors"])
        self.assertEqual(batch["documents"], ["星港列车"])
        self.assertEqual(batch["metadata"][0]["file_id"], "doc1")

        plugin.vector_search = AsyncMock(return_value=[
            {"id": batch["ids"][0], "metadata": batch["metadata"][0], "distance": 0.0}
        ])
        plugin.vector_list = AsyncMock(return_value={"items": [
            {"id": "doc1_1", "document": "末班车时间"}
        ]})
        response = await engine.retrieve(RetrievalContext(
            query="星港", knowledge_base_id="kb1", creation_settings=context.creation_settings,
            retrieval_settings={"search_type": "hybrid", "retrieval_preset": "balanced", "vector_weight": None},
        ))
        search = plugin.vector_search.await_args.kwargs
        self.assertEqual(search["search_type"], SearchType.FULL_TEXT)
        self.assertEqual(search["query_text"], "星港")
        self.assertEqual(search["query_vector"], [])
        self.assertIsNone(search["vector_weight"])
        self.assertIn("星港列车", response.results[0].content[0]["text"])
        self.assertEqual(response.results[0].metadata["context_after"], "末班车时间")
        self.assertTrue(await engine.delete_document("kb1", "doc1"))
        self.assertEqual(plugin.deletes, [{"collection_id": "kb1", "file_ids": ["doc1"]}])
        self.assertEqual(plugin.embeddings, 0)
        recent = (await plugin.telemetry.snapshot())["recent"]
        self.assertEqual(recent["embedding"], [])
        self.assertIn("text_upsert", recent["ingest"][0]["stage_durations_ms"])
        self.assertEqual(recent["retrieval"][0]["search_type"], "full_text")
        self.assertIn("full_text_search", response.metadata["stage_durations_ms"])
        self.assertNotIn("vector_search", response.metadata["stage_durations_ms"])
        self.assertNotIn("query_embedding", response.metadata["stage_durations_ms"])

    async def test_text_only_rewrite_never_embeds(self):
        plugin = ControllableStoragePlugin()
        plugin.invoke_llm = AsyncMock(return_value=SimpleNamespace(content="timetable"))
        engine = await bound_engine(plugin)
        for rewrite in ("hyde", "multi_query", "step_back"):
            with self.subTest(rewrite=rewrite):
                plugin.vector_search = AsyncMock(return_value=[])
                await engine.retrieve(RetrievalContext(
                    query="last train", knowledge_base_id="kb1",
                    creation_settings={"embedding_model_uuid": " "},
                    retrieval_settings={
                        "search_type": "vector",
                        "query_rewrite": rewrite,
                        "rewrite_llm_model_uuid": "llm1",
                    },
                ))
                searches = [call.kwargs for call in plugin.vector_search.await_args_list]
                self.assertIn("timetable", [search["query_text"] for search in searches])
                for search in searches:
                    self.assertEqual(search["search_type"], SearchType.FULL_TEXT)
                    self.assertEqual(search["query_vector"], [])
                self.assertEqual(plugin.embeddings, 0)

    async def test_markdown_search_text_is_independent_of_editable_source(self):
        source = "**加粗** 和 [链接](manual.md)\n\n|站点|时间|\n|---|---|\n|星港|22:35|\n"
        for kind in ("legacy", "upload", "edit"):
            with self.subTest(kind=kind):
                plugin = ControllableStoragePlugin()
                engine = await bound_engine(plugin)
                context = ingest_context(source)
                context.file_object.metadata.filename = "guide.md"
                context.creation_settings.pop("embedding_model_uuid")
                if kind != "edit":
                    context.parsed_content = None
                    plugin.get_knowledge_file_stream = AsyncMock(return_value=source.encode())
                if kind == "upload":
                    context.file_object.metadata.extra = {"return_markdown": True}
                result = await engine.ingest(context)
                self.assertEqual(result.status, DocumentStatus.COMPLETED)
                self.assertEqual(result.metadata, {"markdown": source} if kind == "upload" else {})
                self.assertEqual(plugin.upserts[0]["documents"], ["加粗 和 链接\n站点 | 时间\n--- | ---\n星港 | 22:35"])
                self.assertEqual(plugin.embeddings, 0)

    async def test_full_markdown_is_captured_before_chunking_and_can_be_read_without_indexing(self):
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)
        source = "# 手册\n\n" + "带 **格式** 的段落。\n\n" * 32
        context = ingest_context(source)
        context.file_object.metadata.extra = {"return_markdown": True}
        result = await engine.ingest(context)
        self.assertGreater(result.chunks_created, 1)
        self.assertEqual(result.metadata["markdown"], source)

        plugin.upserts.clear()
        context.parsed_content = None
        context.file_object.metadata.filename = "original.md"
        context.file_object.metadata.extra["parse_only"] = True
        async def read_original(_path):
            return source.encode()
        plugin.get_knowledge_file_stream = read_original
        result = await engine.ingest(context)
        self.assertEqual(result.metadata["markdown"], source)
        self.assertEqual(result.chunks_created, 0)
        self.assertFalse(plugin.upserts)

    async def test_ingest_uses_external_parse_result_without_reading_file(self):
        engine = LangRAG()
        plugin = RecordingIngestPlugin()
        await attach_installation_state(plugin)
        engine.plugin = plugin

        context = IngestionContext(
            file_object=FileObject(
                metadata=FileMetadata(
                    filename="sample.txt",
                    file_size=12,
                    mime_type="text/plain",
                    document_id="doc1",
                    knowledge_base_id="kb1",
                ),
                storage_path="/missing/sample.txt",
            ),
            knowledge_base_id="kb1",
            creation_settings={
                "embedding_model_uuid": "emb1",
                "chunk_size": 100,
                "overlap": 0,
            },
            parsed_content=ParseResult(text="external parser text"),
        )

        result = await engine.ingest(context)

        self.assertEqual(result.status, DocumentStatus.COMPLETED)
        self.assertFalse(plugin.read_called)
        self.assertEqual(result.chunks_created, 1)
        self.assertEqual(plugin.upserts[0]["documents"], ["external parser text"])
        self.assertEqual(plugin.upserts[0]["vectors"], [[0.0]])

    async def test_context_window_uses_parent_child_id_scheme(self):
        engine = LangRAG()
        engine.plugin = RecordingVectorPlugin(
            {
                "doc1_p1_c0": {
                    "id": "doc1_p1_c0",
                    "metadata": {"text": "previous parent"},
                },
                "doc1_p3_c0": {
                    "id": "doc1_p3_c0",
                    "metadata": {"text": "next parent"},
                },
            }
        )
        results = [
            {
                "metadata": {
                    "document_id": "doc1",
                    "index_type": "parent_child",
                    "parent_index": 2,
                }
            }
        ]

        await engine._expand_context(results, "kb1", 1)

        self.assertEqual(set(engine.plugin.requested_ids), {"doc1_p1_c0", "doc1_p3_c0"})
        self.assertEqual(results[0]["metadata"]["context_before"], "previous parent")
        self.assertEqual(results[0]["metadata"]["context_after"], "next parent")

    async def test_reading_an_edited_document_uses_only_the_published_generation(self):
        generation = "edit:" + "a" * 32 + ":doc1"
        engine = LangRAG()
        listing = AsyncMock(return_value={"items": [
            {"id": "doc1_0", "document": "before editing"},
            {"id": generation + "_0", "document": "current text"},
            {"id": "edit:upload:doc1_2", "document": "old text"},
        ]})
        engine.plugin = SimpleNamespace(vector_list=listing)
        meta = {"document_id": "doc1", "index_generation": generation, "chunk_index": 1}
        await engine._expand_context([{"metadata": meta}], "kb1", 1)
        self.assertEqual(listing.await_args.kwargs["filters"], {"file_id": "doc1", "chunk_index": {"$in": [0, 2]}})
        self.assertEqual(meta["context_before"], "current text")
        self.assertNotIn("context_after", meta)

    def test_neighbor_id_supports_all_index_types(self):
        self.assertEqual(
            LangRAG._neighbor_id(
                {"document_id": "doc1", "index_type": "chunk", "chunk_index": 2},
                -1,
            ),
            "doc1_1",
        )
        self.assertEqual(
            LangRAG._neighbor_id(
                {"document_id": "doc1", "index_type": "qa", "chunk_index": "2"},
                1,
            ),
            "doc1_3_qa0",
        )
        self.assertEqual(
            LangRAG._neighbor_id(
                {
                    "document_id": "doc1",
                    "index_type": "parent_child",
                    "parent_index": 2,
                },
                1,
            ),
            "doc1_p3_c0",
        )

    async def test_retrieve_uses_host_rerank_model_with_overfetched_candidates(self):
        engine = LangRAG()
        plugin = RecordingRetrievePlugin()
        await attach_installation_state(plugin)
        engine.plugin = plugin

        response = await engine.retrieve(
            RetrievalContext(
                query="candidate",
                knowledge_base_id="kb1",
                creation_settings={
                    "embedding_model_uuid": "emb1",
                    "index_type": "chunk",
                },
                retrieval_settings={
                    "top_k": 2,
                    "rerank": "rerank_model",
                    "rerank_model_uuid": "rerank1",
                },
            )
        )

        self.assertEqual(plugin.search_top_k, 6)
        self.assertEqual(len(plugin.rerank_documents), 6)
        self.assertEqual(plugin.rerank_top_k, 2)
        self.assertEqual([entry.id for entry in response.results], ["chunk-2", "chunk-0"])
        self.assertEqual(response.results[0].score, 0.95)
        self.assertTrue(response.metadata["trace_id"].startswith("retrieval-"))
        self.assertTrue(response.metadata["trace_spans"])
        self.assertTrue(
            all(span["trace_id"] == response.metadata["trace_id"] for span in response.metadata["trace_spans"])
        )
        self.assertIn("vector_search", {span["name"] for span in response.metadata["trace_spans"]})

        recent = (await plugin.telemetry.snapshot())["recent"]["retrieval"][0]
        self.assertEqual(recent["trace_id"], response.metadata["trace_id"])
        self.assertEqual(recent["trace_spans"], response.metadata["trace_spans"])

    async def test_synthetic_rerank_distances_are_nonnegative_and_ordered(self):
        for mode, model_key in (("llm", "rerank_llm_model_uuid"), ("rerank_model", "rerank_model_uuid")):
            with self.subTest(mode=mode):
                engine = LangRAG()
                plugin = RecordingRetrievePlugin()
                plugin.invoke_llm = AsyncMock(return_value=SimpleNamespace(content="2,0"))
                await attach_installation_state(plugin)
                engine.plugin = plugin
                response = await engine.retrieve(
                    RetrievalContext(
                        query="candidate",
                        knowledge_base_id="kb1",
                        creation_settings={"embedding_model_uuid": "emb1"},
                        retrieval_settings={"top_k": 2, "rerank": mode, model_key: "ranker"},
                    )
                )

                first, second = response.results
                self.assertEqual([first.id, second.id], ["chunk-2", "chunk-0"])
                # LocalAgent merges distances across knowledge bases before applying top_k.
                # A negative synthetic distance would displace another base's zero-distance hit.
                self.assertGreaterEqual(first.distance, 0.0, "negative synthetic rerank distance")
                self.assertLess(first.distance, second.distance)

    async def test_retrieve_renders_context_window_into_content_text(self):
        engine = LangRAG()

        class ContextPlugin(RecordingRetrievePlugin):
            async def vector_get_by_ids(self, collection_id, ids):
                items = {
                    "doc1_0": {"id": "doc1_0", "metadata": {"text": "chunk zero before"}},
                    "doc1_2": {"id": "doc1_2", "metadata": {"text": "chunk two after"}},
                }
                return [items[item_id] for item_id in ids if item_id in items]

            async def vector_search(self, **kwargs):
                self.search_top_k = kwargs["top_k"]
                return [
                    {
                        "id": "doc1_1",
                        "distance": 0.1,
                        "metadata": {
                            "text": "center hit",
                            "document_name": "doc.txt",
                            "document_id": "doc1",
                            "chunk_index": 1,
                            "index_type": "chunk",
                        },
                    }
                ]

        plugin = ContextPlugin()
        await attach_installation_state(plugin)
        engine.plugin = plugin

        response = await engine.retrieve(
            RetrievalContext(
                query="center",
                knowledge_base_id="kb1",
                creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
                retrieval_settings={"top_k": 1, "context_window": 1},
            )
        )
        text = response.results[0].content[0]["text"]
        self.assertIn("[Previous Context]\nchunk zero before", text)
        self.assertIn("center hit", text)
        self.assertIn("[Following Context]\nchunk two after", text)
        self.assertEqual(response.results[0].metadata["context_before"], "chunk zero before")
        self.assertEqual(response.results[0].metadata["context_after"], "chunk two after")

    async def test_retrieve_expands_context_window_via_vector_list_when_get_by_ids_absent(self):
        engine = LangRAG()

        class VectorListOnlyPlugin(RecordingRetrievePlugin):
            def __init__(self, fail_in_filter: bool = False):
                super().__init__()
                self.fail_in_filter = fail_in_filter
                self.list_calls = []

            async def vector_search(self, **kwargs):
                self.search_top_k = kwargs["top_k"]
                return [
                    {
                        "id": "doc1_1",
                        "distance": 0.1,
                        "metadata": {
                            "text": "center hit",
                            "document_name": "doc.txt",
                            "document_id": "doc1",
                            "chunk_index": 1,
                            "index_type": "chunk",
                        },
                    }
                ]

            async def vector_list(self, collection_id, filters=None, limit=20, offset=0):
                self.list_calls.append(filters)
                if self.fail_in_filter and "$in" in filters.get("chunk_index", {}):
                    raise RuntimeError("$in operator unsupported")
                return {
                    "items": [
                        {"id": "doc1_0", "document": "chunk zero from document", "metadata": {"chunk_index": 0}},
                        {"id": "doc1_2", "metadata": {"text": "chunk two from metadata", "chunk_index": 2}},
                        {"id": "doc1_5", "metadata": {"text": "unrelated chunk", "chunk_index": 5}},
                    ],
                    "total": 3,
                }

        plugin = VectorListOnlyPlugin(fail_in_filter=False)
        await attach_installation_state(plugin)
        engine.plugin = plugin
        response = await engine.retrieve(
            RetrievalContext(
                query="center",
                knowledge_base_id="kb1",
                creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
                retrieval_settings={"top_k": 1, "context_window": 1},
            )
        )
        self.assertEqual(len(plugin.list_calls), 1)
        self.assertEqual(plugin.list_calls[0], {"file_id": "doc1", "chunk_index": {"$in": [0, 2]}})
        text = response.results[0].content[0]["text"]
        self.assertIn("[Previous Context]\nchunk zero from document", text)
        self.assertIn("[Following Context]\nchunk two from metadata", text)
        self.assertEqual(response.results[0].metadata["context_before"], "chunk zero from document")
        self.assertEqual(response.results[0].metadata["context_after"], "chunk two from metadata")

        fallback_plugin = VectorListOnlyPlugin(fail_in_filter=True)
        await attach_installation_state(fallback_plugin)
        engine.plugin = fallback_plugin
        fallback_resp = await engine.retrieve(
            RetrievalContext(
                query="center",
                knowledge_base_id="kb1",
                creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
                retrieval_settings={"top_k": 1, "context_window": 1},
            )
        )
        self.assertEqual(len(fallback_plugin.list_calls), 2)
        self.assertEqual(fallback_plugin.list_calls[1], {"file_id": "doc1"})
        self.assertEqual(fallback_resp.results[0].metadata["context_before"], "chunk zero from document")
        self.assertEqual(fallback_resp.results[0].metadata["context_after"], "chunk two from metadata")

    async def test_context_window_pages_past_children_of_the_previous_parent(self):
        rows = [{"id": f"doc1_p0_c{i}", "document": "previous"} for i in range(41)]
        rows.append({"id": "doc1_p2_c0", "document": "following"})
        rows.extend({"id": f"doc1_p2_c{i}", "document": "extra"} for i in range(1, 30))

        async def listing(*, collection_id, filters, limit, offset):
            return {"items": rows[offset:offset + limit], "total": len(rows)}

        engine = LangRAG()
        engine.plugin = SimpleNamespace(vector_list=AsyncMock(side_effect=listing))
        meta = {"document_id": "doc1", "index_type": "parent_child", "parent_index": 1}
        await engine._expand_context([{"metadata": meta}], "kb1", 1)

        self.assertEqual(meta["context_before"], "previous")
        self.assertEqual(meta["context_after"], "following")
        calls = engine.plugin.vector_list.await_args_list
        self.assertEqual([call.kwargs["offset"] for call in calls], [0, 20, 40])
        for call in calls:
            self.assertEqual(call.kwargs["filters"], {"file_id": "doc1", "parent_index": {"$in": [0, 2]}})

    async def test_context_window_pages_file_fallback_for_qa_with_unknown_total(self):
        first = [{"id": f"doc1_{i}_qa{q}", "document": f"{i}-{q}"} for i in range(20) for q in range(5)]
        listing = AsyncMock(side_effect=[
            RuntimeError("$in operator unsupported"),
            {"items": first, "total": -1},
            {"items": [{"id": "doc1_20_qa0", "document": "following"}], "total": -1},
        ])
        engine = LangRAG()
        engine.plugin = SimpleNamespace(vector_list=listing)
        meta = {"document_id": "doc1", "index_type": "qa", "chunk_index": 19}
        await engine._expand_context([{"metadata": meta}], "kb1", 1)

        self.assertEqual(meta["context_before"], "18-0")
        self.assertEqual(meta["context_after"], "following")
        calls = listing.await_args_list
        self.assertEqual([call.kwargs["offset"] for call in calls], [0, 0, 100])
        for call in calls[1:]:
            self.assertEqual(call.kwargs["filters"], {"file_id": "doc1"})

    async def test_context_window_keeps_available_parent_when_next_is_missing(self):
        page = [{"id": f"doc1_p0_c{i}", "document": "previous"} for i in range(20)]
        for case, responses in (
            ("last page", [{"items": page, "total": 20}]),
            ("empty page", [page, []]),
            ("repeated page", [page, page]),
            ("page failure", [page, RuntimeError("listing failed")]),
        ):
            with self.subTest(case=case):
                listing = AsyncMock(side_effect=responses)
                engine = LangRAG()
                engine.plugin = SimpleNamespace(vector_list=listing)
                meta = {"document_id": "doc1", "index_type": "parent_child", "parent_index": 1}
                await engine._expand_context([{"metadata": meta}], "kb1", 1)

                self.assertEqual(meta["context_before"], "previous")
                self.assertNotIn("context_after", meta)
                self.assertEqual(listing.await_count, len(responses))

    async def test_retrieve_auto_search_uses_hybrid_and_falls_back_to_vector(self):
        engine = LangRAG()

        class AutoFallbackPlugin(RecordingRetrievePlugin):
            def __init__(self, fail_hybrid: bool):
                super().__init__()
                self.fail_hybrid = fail_hybrid
                self.search_modes = []

            async def vector_search(self, **kwargs):
                self.search_modes.append(kwargs.get("search_type"))
                if self.fail_hybrid and str(kwargs.get("search_type")) in ("hybrid", "SearchType.HYBRID"):
                    raise RuntimeError("hybrid unsupported")
                return await super().vector_search(**kwargs)

        hybrid_plugin = AutoFallbackPlugin(fail_hybrid=False)
        await attach_installation_state(hybrid_plugin)
        engine.plugin = hybrid_plugin
        await engine.retrieve(
            RetrievalContext(
                query="q",
                knowledge_base_id="kb1",
                creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
                retrieval_settings={"top_k": 2, "search_type": "auto"},
            )
        )
        self.assertEqual(hybrid_plugin.search_modes, [SearchType.HYBRID])

        fallback_plugin = AutoFallbackPlugin(fail_hybrid=True)
        await attach_installation_state(fallback_plugin)
        engine.plugin = fallback_plugin
        await engine.retrieve(
            RetrievalContext(
                query="q",
                knowledge_base_id="kb1",
                creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
                retrieval_settings={"top_k": 2, "search_type": "auto"},
            )
        )
        self.assertEqual(fallback_plugin.search_modes, [SearchType.HYBRID, SearchType.VECTOR])

    async def test_retrieve_preset_balanced_and_high_precision(self):
        engine = LangRAG()

        class PresetPlugin(RecordingRetrievePlugin):
            def __init__(self):
                super().__init__()
                self.search_modes = []

            async def vector_search(self, **kwargs):
                self.search_modes.append(kwargs.get("search_type"))
                return await super().vector_search(**kwargs)

            async def invoke_rerank(self, rerank_model_uuid, query, documents, top_k=None):
                self.rerank_documents = list(documents)
                self.rerank_top_k = top_k
                return [{"index": 0, "relevance_score": 0.9}]

        balanced_plugin = PresetPlugin()
        await attach_installation_state(balanced_plugin)
        engine.plugin = balanced_plugin
        await engine.retrieve(
            RetrievalContext(
                query="q",
                knowledge_base_id="kb1",
                creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
                retrieval_settings={"retrieval_preset": "balanced"},
            )
        )
        self.assertEqual(balanced_plugin.search_modes, [SearchType.HYBRID])
        self.assertEqual(balanced_plugin.search_top_k, 8)
        self.assertEqual(balanced_plugin.rerank_documents, [])

        hp_plugin = PresetPlugin()
        await attach_installation_state(hp_plugin)
        engine.plugin = hp_plugin
        await engine.retrieve(
            RetrievalContext(
                query="q",
                knowledge_base_id="kb1",
                creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
                retrieval_settings={
                    "retrieval_preset": "high_precision",
                    "rerank_model_uuid": "rerank1",
                },
            )
        )
        self.assertEqual(hp_plugin.rerank_top_k, 8)
        self.assertEqual(len(hp_plugin.rerank_documents), 24)

    async def test_llm_rerank_preserves_passages_up_to_800_chars(self):
        from components.knowledge_engine.rerank import llm_rerank

        captured = {}

        class LLMPlugin:
            async def invoke_llm(self, llm_uuid, messages):
                captured["prompt"] = messages[0].content
                return type("Resp", (), {"content": "0"})()

        long_passage = "A" * 500 + " TARGET_TAIL_DETAIL"
        results = [{"id": "c0", "metadata": {"text": long_passage}}]
        await llm_rerank(LLMPlugin(), "llm1", "detail", results, top_k=1)
        self.assertIn("TARGET_TAIL_DETAIL", captured["prompt"])


class LangRAGRevisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_independent_paragraphs_embed_only_the_change_at_its_new_position(self):
        first, repeated, tail = (letter * 300 + "\n\n" for letter in "abc")
        old = [first, repeated, repeated, tail]
        inserted = "x" * 300 + "\n\n"
        for updated, ranges in (
            ([first, repeated, inserted, repeated, tail], [[0, 0, 2], [2, 3, 2]]),
            ([first, repeated, "x" + repeated[1:], tail], [[0, 0, 2], [3, 3, 1]]),
        ):
            with self.subTest(count=len(updated)):
                plugin = ControllableStoragePlugin()
                plugin.invoke_embedding = AsyncMock(return_value=[[0.5]])
                engine = await bound_engine(plugin)
                context = revision_context(old, "".join(updated))
                with patch("components.knowledge_engine.chunker._split_recursive", side_effect=AssertionError):
                    result = await engine.ingest(context)
                self.assertEqual(result.status, DocumentStatus.COMPLETED)
                self.assertEqual(result.chunks_created, len(updated))
                self.assertEqual(result.metadata["markdown"], "".join(updated))
                self.assertEqual(result.metadata["reused_chunks"], ranges)
                plugin.invoke_embedding.assert_awaited_once_with("emb1", [updated[2]])
                (batch,) = plugin.upserts
                self.assertEqual(batch["ids"], ["edit:new:doc1_2"])
                self.assertEqual(batch["vectors"], [[0.5]])
                self.assertEqual(batch["documents"], [updated[2]])
                self.assertEqual(batch["metadata"][0]["chunk_index"], 2)

    async def test_no_writes_for_unchanged_text_and_repair_only_missing_vectors(self):
        old = ["á" * 300 + "\n\n", "b" * 300 + "\n\n", "c" * 300]
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)
        context = revision_context(old, "".join(old))
        result = await engine.ingest(context)
        self.assertEqual(result.chunks_created, 3)
        self.assertEqual(result.metadata["reused_chunks"], [[0, 0, 3]])
        self.assertEqual(plugin.embeddings, 0)
        self.assertEqual(plugin.upserts, [])

        context.file_object.metadata.extra["previous_chunks"][1][0] = ""
        result = await engine.ingest(context)
        self.assertEqual(result.chunks_created, 3)
        self.assertEqual(result.metadata["reused_chunks"], [[0, 0, 1], [2, 2, 1]])
        self.assertEqual(plugin.embeddings, 1)
        self.assertEqual(plugin.upserts[0]["documents"], [old[1]])

    async def test_text_only_revision_reuses_a_moved_chunk_once(self):
        a, b = (letter * 300 + "\n\n" for letter in "ab")
        context = revision_context([a, b], b + a + b)
        del context.creation_settings["embedding_model_uuid"]
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)
        result = await engine.ingest(context)
        self.assertEqual(result.chunks_created, 3)
        self.assertEqual(result.metadata["reused_chunks"], [[1, 0, 1], [0, 1, 1]])
        self.assertEqual(plugin.embeddings, 0)
        self.assertIsNone(plugin.upserts[0]["vectors"])
        self.assertEqual(plugin.upserts[0]["ids"], ["edit:new:doc1_2"])

    async def test_legacy_or_non_flat_ingestion_keeps_the_full_strategy(self):
        for case in ("legacy", "unstaged", "sections", "parent_child", "qa"):
            with self.subTest(case=case):
                plugin = ControllableStoragePlugin()
                engine = await bound_engine(plugin)
                context = revision_context(["old"], "old")
                if case == "legacy":
                    del context.file_object.metadata.extra["previous_chunks"]
                elif case == "unstaged":
                    context.file_object.metadata.document_id = "doc1"
                elif case == "sections":
                    context.parsed_content.sections = [SimpleNamespace(content="old", heading="Intro")]
                else:
                    context.creation_settings.update(index_type=case, qa_llm_model_uuid="stub")
                    plugin.invoke_llm = AsyncMock(return_value=SimpleNamespace(content='[{"q":"who","a":"me"}]'))
                result = await engine.ingest(context)
                self.assertEqual(result.status, DocumentStatus.COMPLETED)
                self.assertNotIn("reused_chunks", result.metadata)
                self.assertEqual(plugin.embeddings, 1)
                self.assertEqual(len(plugin.upserts), 1)


class LangRAGFenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_staged_batch_failure_does_not_fence_other_documents(self):
        for embedded in (False, True):
            plugin = ControllableStoragePlugin()
            engine = await bound_engine(plugin)
            plugin.vector_upsert = AsyncMock(side_effect=[None, RuntimeError("second batch failed"), None])
            context = ingest_context("A paragraph to split into chunks.\n\n" * 300)
            if not embedded:
                context.creation_settings.pop("embedding_model_uuid")
            context.file_object.metadata.document_id = "edit:upload:first"
            context.file_object.metadata.extra = {"staged_index": True}
            failed = await engine.ingest(context)
            self.assertEqual(failed.status, DocumentStatus.FAILED)
            self.assertEqual(plugin.vector_upsert.await_count, 2)
            self.assertFalse(any(k.startswith(FENCE_KEY_PREFIX) for k in plugin.data))
            self.assertEqual((await engine.ingest(ingest_context())).status, DocumentStatus.COMPLETED)

    async def test_non_staged_batch_failure_still_fences_the_collection(self):
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)
        plugin.vector_upsert = AsyncMock(side_effect=RuntimeError("unknown outcome"))
        context = ingest_context()
        context.file_object.metadata.extra = {"staged_index": True}
        self.assertEqual((await engine.ingest(context)).status, DocumentStatus.FAILED)
        with self.assertRaisesRegex(RuntimeError, "fenced"):
            await engine.ingest(ingest_context())

    async def test_private_generations_can_be_retired_without_unlocking_legacy_writes(self):
        plugin = ControllableStoragePlugin()
        plugin.delete_release.set()
        engine = await bound_engine(plugin)
        await engine._state.fence(plugin, "kb1", "previous upload unknown")
        restarted = await bound_engine(plugin)
        context = ingest_context()
        context.file_object.metadata.document_id = "edit:upload:new"
        context.file_object.metadata.extra = {"staged_index": True}
        self.assertEqual((await restarted.ingest(context)).status, DocumentStatus.COMPLETED)
        self.assertTrue(await restarted.delete_document("kb1", "edit:upload:new"))
        with self.assertRaisesRegex(RuntimeError, "fenced"):
            await restarted.delete_document("kb1", "legacy")

    async def test_unreadable_fence_store_refuses_mutations_and_recovers(self):
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)

        plugin.reads_offline = True
        # An unreadable fence store is not "no fence": nothing may be dispatched,
        # and the failure reports the underlying storage error for diagnosis.
        with self.assertRaisesRegex(FenceStateUnavailableError, "fence store offline"):
            await engine.ingest(ingest_context())
        with self.assertRaisesRegex(FenceStateUnavailableError, "fence store offline"):
            await engine.delete_document("kb1", "doc1")
        self.assertEqual(plugin.embeddings, 0)
        self.assertEqual(plugin.upserts, [])
        self.assertEqual(plugin.deletes, [])

        # The failed read was not cached, so the retry proceeds normally.
        plugin.reads_offline = False
        result = await engine.ingest(ingest_context())
        self.assertEqual(result.status, DocumentStatus.COMPLETED)
        self.assertEqual(len(plugin.upserts), 1)
        self.assertTrue(await engine.delete_document("kb1", "doc1"))
        self.assertEqual(len(plugin.deletes), 1)

    async def test_cancelled_delete_fences_the_knowledge_base(self):
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)

        task = asyncio.create_task(engine.delete_document("kb1", "doc1"))
        await plugin.delete_entered.wait()
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            # The dispatched delete's outcome is unknown, so no retry may claim
            # deletion while it is still in flight.
            with self.assertRaisesRegex(RuntimeError, "fenced"):
                await engine.delete_document("kb1", "doc1")
        finally:
            plugin.delete_release.set()
            await asyncio.gather(task, return_exceptions=True)

        # The dispatched delete ran exactly once, and the fence is durable: a
        # restarted worker refuses the same knowledge base.
        self.assertEqual(len(plugin.deletes), 1)
        self.assertTrue(any(key.startswith(FENCE_KEY_PREFIX) for key in plugin.data))
        restarted = LangRAG()
        restarted.plugin = plugin
        with self.assertRaisesRegex(RuntimeError, "fenced"):
            await restarted.delete_document("kb1", "doc1")
        self.assertEqual(len(plugin.deletes), 1)

        # The caller never observed a confirmed removal, so no delete record
        # claims one; LangRAG holds no document mapping to mark deleted because
        # the Host vector store is the record of what exists.
        recent = (await plugin.telemetry.snapshot())["recent"]["delete"]
        self.assertNotIn(True, [event.get("deleted") for event in recent])

    async def test_deterministic_validation_error_does_not_fence(self):
        plugin = ControllableStoragePlugin()
        engine = await bound_engine(plugin)

        oversized = await engine.ingest(
            ingest_context(text="x" * (PARSED_TEXT_LIMIT_BYTES + 1))
        )
        self.assertEqual(oversized.status, DocumentStatus.FAILED)
        self.assertEqual(plugin.upserts, [])

        # Rejected before any dispatch: the knowledge base stays usable.
        result = await engine.ingest(ingest_context())
        self.assertEqual(result.status, DocumentStatus.COMPLETED)
        self.assertEqual(len(plugin.upserts), 1)
        self.assertFalse(engine._state.is_fenced(engine._state.binding(plugin), "kb1"))
        self.assertFalse(any(key.startswith(FENCE_KEY_PREFIX) for key in plugin.data))


if __name__ == "__main__":
    unittest.main()
