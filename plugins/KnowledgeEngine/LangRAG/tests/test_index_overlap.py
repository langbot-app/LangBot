import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from benchmarks.sdk_stubs import install_stubs


class IndexOverlapTests(unittest.IsolatedAsyncioTestCase):
    async def test_strategies_respect_explicit_overlap_and_keep_default(self):
        install_stubs()
        from components.knowledge_engine.strategies import get_strategy

        # Unique characters and no separators give observable, deterministic boundaries.
        text = ''.join(chr(0x4E00 + i) for i in range(128))
        for settings, overlap in (({}, 50), ({'overlap': None}, 50), ({'overlap': ''}, 50), ({'overlap': 16}, 16), ({'overlap': 0}, 0)):
            starts = [0]
            while starts[-1] + 64 < len(text):
                starts.append(starts[-1] + 64 - overlap)
            expected = [text[start : start + 64] for start in starts]
            for strategy, field in (('chunk', 'text'), ('parent_child', 'child_text'), ('qa', 'source_chunk')):
                for sections in (None, [SimpleNamespace(content=text)]):
                    with self.subTest(strategy=strategy, settings=settings, structured=bool(sections)):
                        plugin = SimpleNamespace(
                            invoke_llm=AsyncMock(
                                return_value=SimpleNamespace(
                                    content='[{"q":"question","a":"answer"}]',
                                )
                            )
                        )
                        batches = get_strategy(strategy).build_chunks_and_metadata(
                            text,
                            'doc',
                            'notes.txt',
                            {
                                'chunk_size': 64,
                                'child_chunk_size': 64,
                                'parent_chunk_size': 512,
                                'qa_llm_model_uuid': 'stub',
                                **settings,
                            },
                            plugin,
                            sections=sections,
                        )
                        chunks = [record[field] async for _, _, records in batches for record in records]
                        self.assertEqual(chunks, expected)
                        if strategy == 'qa':
                            self.assertEqual(plugin.invoke_llm.await_count, len(expected))
