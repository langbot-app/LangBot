import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from benchmarks.sdk_stubs import install_stubs


class LLMRerankTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_final_ranking_selects_passages(self):
        install_stubs()
        from components.knowledge_engine.rerank import llm_rerank

        for response, expected in (
            ('2,0,1', ['c2', 'c0']),
            ('<think>\nCompare 0 and 1 first.\n</think>\n2,0,1', ['c2', 'c0']),
            ('<think>Compare 2 and 1</think>', ['c0', 'c1']),
            ('<think>Compare 2 and 1', ['c0', 'c1']),
        ):
            with self.subTest(response=response):
                plugin = SimpleNamespace(invoke_llm=AsyncMock(return_value=SimpleNamespace(content=response)))
                hits = [{'id': f'c{i}', 'metadata': {'text': f'Passage {i}'}} for i in range(3)]
                ranked = await llm_rerank(plugin, 'llm1', 'query', hits, top_k=2)
                self.assertEqual([hit['id'] for hit in ranked], expected)
