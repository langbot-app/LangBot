import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypothesis import given, strategies as st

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

    async def test_repeated_and_partial_rankings_preserve_unique_passages(self):
        install_stubs()
        from components.knowledge_engine.rerank import llm_rerank

        # Keep the first occurrence of a valid rank, then fill in retrieval order.
        for response in ('2,2,0,1', '2', '99,2,99'):
            plugin = SimpleNamespace(invoke_llm=AsyncMock(return_value=SimpleNamespace(content=response)))
            hits = [{'id': i, 'metadata': {'text': str(i)}} for i in range(3)]
            ranked = await llm_rerank(plugin, 'llm', 'query', hits, top_k=3)
            self.assertEqual([hit['id'] for hit in ranked], [2, 0, 1], 'lost or repeated a ranked passage')


class RankingProperties(unittest.TestCase):
    @given(st.permutations([0, 1, 2, 3]), st.lists(st.integers(0, 9), max_size=10))
    def test_reasoning_and_repeated_indices_preserve_first_occurrence(self, order, reasoning):
        install_stubs()
        from components.knowledge_engine.rerank import _parse_ranking

        repeated = ','.join(str(index) for index in order for _ in range(2))
        response = f'<think>{reasoning}</think>\n{repeated}'
        self.assertEqual(_parse_ranking(response, len(order)), list(order))
