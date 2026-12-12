import json
import unittest
from unittest.mock import AsyncMock

from benchmarks.sdk_stubs import install_stubs

install_stubs()

from benchmarks.state_fixture import attach_installation_state
from components.knowledge_engine.langrag import LangRAG
from components.knowledge_engine.query_rewrite import retrieve_with_rewrite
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

    async def test_multi_query_full_text_uses_rewritten_query_text_without_embedding(self):
        plugin = RewritePlugin("variant one\nvariant two\nvariant three")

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
        )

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


if __name__ == "__main__":
    unittest.main()
