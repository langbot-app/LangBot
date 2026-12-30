import json
import unittest
from unittest.mock import AsyncMock, patch

from benchmarks.sdk_stubs import install_stubs

install_stubs()

from benchmarks.state_fixture import attach_installation_state
from components.knowledge_engine.langrag import LangRAG
from components.knowledge_engine.query_rewrite import retrieve_with_rewrite, search_with_fallback
from components.knowledge_engine.strategies import get_strategy
from langbot_plugin.api.entities.builtin.rag import RetrievalContext


class LLMResponse:
    def __init__(self, content):
        self.content = content


class RewritePlugin:
    def __init__(self, llm_response):
        self.llm_response = llm_response
        self.embedding_calls = []
        self.search_query_texts = []

    async def invoke_llm(self, llm_uuid, messages):
        return LLMResponse(self.llm_response)

    async def invoke_embedding(self, embedding_model_uuid, texts):
        self.embedding_calls.append(list(texts))
        return [[float(i)] for i, _ in enumerate(texts)]

    async def vector_search(self, **kwargs):
        query_text = kwargs["query_text"]
        self.search_query_texts.append(query_text)
        return [
            {
                "id": query_text,
                "distance": float(len(self.search_query_texts)),
                "metadata": {"text": query_text},
            }
        ]


class QueryRewriteTests(unittest.IsolatedAsyncioTestCase):
    async def keyword_search(self, mode, model, reply, *, embedding_model=""):
        query = "钱什么时候退回来"
        plugin = RewritePlugin(None)
        await attach_installation_state(plugin)
        plugin.invoke_llm = AsyncMock(return_value=LLMResponse(reply))
        if isinstance(reply, Exception):
            plugin.invoke_llm.side_effect = reply
        plugin.vector_search = AsyncMock(return_value=[])
        engine = LangRAG()
        engine.plugin = plugin
        await engine.retrieve(RetrievalContext(
            query=query,
            knowledge_base_id="kb1",
            filters={"file_id": "doc1"},
            creation_settings={"embedding_model_uuid": embedding_model},
            retrieval_settings={
                "search_type": mode,
                "query_rewrite": "keywords",
                "rewrite_llm_model_uuid": model,
                "top_k": 2,
            },
        ))
        plugin.vector_search.assert_awaited_once()
        search = plugin.vector_search.await_args.kwargs
        self.assertEqual(search["collection_id"], "kb1")
        self.assertEqual(search["filters"], {"file_id": "doc1"})
        self.assertEqual(search["top_k"], 2)
        event = (await plugin.telemetry.snapshot())["recent"]["retrieval"][0]
        actual = mode if embedding_model else "full_text"
        self.assertEqual(event["search_type"], actual)
        self.assertIn(actual + "_search", event["stage_durations_ms"])
        return plugin, search, query

    async def test_keywords_extend_lexical_query_once_with_bounded_unique_terms(self):
        reply = json.dumps(
            ["退款", "退款", "钱", "", 12, "x" * 65, "到账", "ETA", "eta", "时限", "周期", "退回", "退单", "返款"],
            ensure_ascii=False,
        )
        plugin, search, query = await self.keyword_search("hybrid", "llm1", reply)
        model, messages = plugin.invoke_llm.await_args.args
        self.assertEqual((model, messages[-1].content), ("llm1", query))
        self.assertEqual(plugin.embedding_calls, [])
        self.assertEqual(search["search_type"], "full_text")
        self.assertEqual(search["query_vector"], [])
        self.assertEqual(search["query_text"], query + " 退款 到账 ETA 时限 周期 退单")

    async def test_keywords_preserve_original_query_on_missing_model_invalid_reply_or_provider_error(self):
        cases = [
            ("", "[]"), ("llm1", ""), ("llm1", "not JSON"), ("llm1", "{}"),
            ("llm1", '["钱", ""]'), ("llm1", RuntimeError("unavailable")),
        ]
        for model, reply in cases:
            with self.subTest(model=model, reply=reply):
                plugin, search, query = await self.keyword_search("full_text", model, reply)
                self.assertEqual(plugin.invoke_llm.await_count, int(bool(model)))
                self.assertEqual(plugin.embedding_calls, [])
                self.assertEqual(search["query_text"], query)

    async def test_keywords_keep_hybrid_embedding_on_original_and_skip_model_in_vector_only(self):
        for mode in ["hybrid", "vector"]:
            with self.subTest(mode=mode):
                plugin, search, query = await self.keyword_search(mode, "llm1", '["退款"]', embedding_model="emb1")
                self.assertEqual(plugin.embedding_calls, [[query]])
                self.assertEqual(search["search_type"], mode)
                self.assertEqual(search["query_text"], query + (" 退款" if mode == "hybrid" else ""))
                self.assertEqual(plugin.invoke_llm.await_count, int(mode == "hybrid"))

    async def rewritten_hits(self, strategy, replies, *, mode="vector", rewrite="variant"):
        engine = LangRAG()
        engine.plugin = await attach_installation_state(RewritePlugin(rewrite))
        engine.plugin.vector_search = AsyncMock(side_effect=replies)
        response = await engine.retrieve(RetrievalContext(
            query="original",
            knowledge_base_id="kb1",
            creation_settings={"embedding_model_uuid": "emb1", "index_type": "chunk"},
            retrieval_settings={
                "search_type": mode,
                "query_rewrite": strategy,
                "rewrite_llm_model_uuid": "llm1",
                "top_k": 2,
            },
        ))
        return response.results

    async def test_vector_rewrites_keep_best_hit_before_top_k(self):
        for strategy in ("multi_query", "step_back"):
            with self.subTest(strategy=strategy):
                hits = await self.rewritten_hits(strategy, [
                    [{"id": "A", "distance": 0.2}, {"id": "B", "distance": 0.8, "score": 0.1}],
                    [
                        {"id": "B", "distance": 0.01, "score": 0.9, "metadata": {"text": "winner"}},
                        {"id": "C", "distance": 0.3},
                    ],
                ])
                self.assertEqual([(hit.id, hit.distance) for hit in hits], [("B", 0.01), ("A", 0.2)])
                self.assertEqual(hits[0].score, 0.9)
                self.assertEqual(hits[0].metadata["text"], "winner")

    async def test_score_alone_cannot_supply_a_retrieval_distance(self):
        with self.assertRaisesRegex(ValueError, "required distance"):
            await self.rewritten_hits("multi_query", [[{"id": "A", "score": 0.9}], []])

    def test_index_deduplication_ignores_scores_and_prefers_measured_distances(self):
        for index_type in ("parent_child", "qa"):
            with self.subTest(index_type=index_type):
                strategy = get_strategy(index_type)
                meta = {"document_id": "doc", "parent_index": 1, "chunk_index": 1}
                hits = [
                    {"id": "first", "metadata": meta, "score": 0.9},
                    {"id": "second", "metadata": meta, "score": 0.1},
                ]
                self.assertEqual(strategy.postprocess_results(hits, 1), [hits[0]])
                hits.append({"id": "nearest", "metadata": meta, "distance": 0.0})
                self.assertEqual(strategy.postprocess_results(hits, 1), [hits[2]])

    async def test_multi_query_vector_ranking_is_independent_of_variant_order(self):
        rows = {
            "original": [{"id": "A", "distance": 0.2}],
            "weak": [{"id": "C", "distance": 0.3}, {"id": "B", "distance": 0.8}],
            "strong": [{"id": "B", "distance": 0.01}],
        }
        for rewrite in ("weak\nstrong", "strong\nweak"):
            with self.subTest(rewrite=rewrite):
                hits = await self.rewritten_hits(
                    "multi_query", lambda **kw: rows[kw["query_text"]], rewrite=rewrite
                )
                self.assertEqual([(hit.id, hit.distance) for hit in hits], [("B", 0.01), ("A", 0.2)])

    async def test_step_back_keeps_first_hit_on_ties_and_in_mixed_search(self):
        original = [{"id": "B", "distance": 0.2, "metadata": {"text": "first"}}, {"id": "A", "distance": 0.2}]
        for mode, replies in [
            ("vector", [original, [{"id": "B", "distance": 0.2}]]),
            ("auto", [original, RuntimeError("hybrid unavailable"), [{"id": "B", "distance": 0.01}]]),
        ]:
            with self.subTest(mode=mode):
                hits = await self.rewritten_hits("step_back", replies, mode=mode)
                self.assertEqual([(hit.id, hit.distance) for hit in hits], [("B", 0.2), ("A", 0.2)])
                self.assertEqual(hits[0].metadata["text"], "first")

    async def test_multi_query_full_text_uses_rewritten_query_text_without_embedding(self):
        plugin = RewritePlugin("variant one\nvariant two\nvariant three")
        stages = {}

        await retrieve_with_rewrite(
            plugin=plugin,
            query="original",
            query_rewrite="multi_query",
            rewrite_llm="llm1",
            collection_id="kb1",
            embedding_model_uuid="emb1",
            fetch_k=5,
            filters=None,
            search_type="full_text",
            stage_durations=stages,
        )

        self.assertIn("rewrite_full_text_search", stages)
        self.assertNotIn("rewrite_vector_search", stages)
        self.assertEqual(plugin.embedding_calls, [])
        self.assertEqual(
            plugin.search_query_texts,
            ["original", "variant one", "variant two", "variant three"],
        )

    async def test_hyde_full_text_uses_hypothetical_document_without_embedding(self):
        plugin = RewritePlugin("hypothetical answer passage")

        await retrieve_with_rewrite(
            plugin=plugin,
            query="original",
            query_rewrite="hyde",
            rewrite_llm="llm1",
            collection_id="kb1",
            embedding_model_uuid="emb1",
            fetch_k=5,
            filters=None,
            search_type="full_text",
        )

        self.assertEqual(plugin.embedding_calls, [])
        self.assertEqual(plugin.search_query_texts, ["hypothetical answer passage"])

    async def test_auto_times_each_attempt_and_propagates_final_failure(self):
        plugin = RewritePlugin(None)
        for vector_reply in ([], RuntimeError("vector unavailable")):
            stages, modes = {}, set()
            plugin.vector_search = AsyncMock(side_effect=[RuntimeError("hybrid unavailable"), vector_reply])
            with patch("components.observability.telemetry.time.perf_counter", side_effect=[0, .025, .035, .038]):
                call = search_with_fallback(plugin, "auto", stage_durations=stages, search_modes=modes)
                if isinstance(vector_reply, Exception):
                    with self.assertRaisesRegex(RuntimeError, "vector unavailable"):
                        await call
                    self.assertEqual(modes, set())
                    self.assertEqual(stages, {"hybrid_failed": 25, "vector_failed": 3})
                else:
                    self.assertEqual(await call, [])
                    self.assertEqual(modes, {"vector"})
                    self.assertEqual(stages, {"hybrid_failed": 25, "vector_search": 3})
            self.assertEqual([c.kwargs["search_type"] for c in plugin.vector_search.await_args_list], ["hybrid", "vector"])

    async def test_rewrite_telemetry_uses_successful_search_modes_after_auto_fallback(self):
        for strategy, replies, mode, stages in [
            ("hyde", [RuntimeError("hybrid unavailable"), []], "vector", {"rewrite_vector_search"}),
            ("step_back", [[], RuntimeError("hybrid unavailable"), []],
             "mixed", {"rewrite_vector_search", "rewrite_hybrid_search"}),
        ]:
            with self.subTest(strategy=strategy):
                engine = LangRAG()
                engine.plugin = await attach_installation_state(RewritePlugin("variant"))
                engine.plugin.vector_search = AsyncMock(side_effect=replies)
                response = await engine.retrieve(RetrievalContext(
                    query="original",
                    knowledge_base_id="kb1",
                    creation_settings={"embedding_model_uuid": "emb1"},
                    retrieval_settings={
                        "search_type": "auto",
                        "query_rewrite": strategy,
                        "rewrite_llm_model_uuid": "llm1",
                    },
                ))
                event = (await engine.plugin.telemetry.snapshot())["recent"]["retrieval"][0]
                self.assertEqual(event["search_type"], mode)
                self.assertEqual(event["result_count"], 0)
                spans = response.metadata["trace_spans"]
                self.assertEqual({s["name"] for s in spans if s["name"].endswith("_search")}, stages)
                self.assertEqual([s["name"] for s in spans if s["status"] == "failed"], ["rewrite_hybrid_failed"])
                self.assertIn("rewrite_hybrid_failed", event["stage_durations_ms"])
                self.assertIn("rewrite_vector_search", event["stage_durations_ms"])


if __name__ == "__main__":
    unittest.main()
