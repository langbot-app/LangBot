import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from benchmarks.sdk_stubs import install_stubs

PAIRS = [
    {'q': 'Which parameter names are supported?', 'a': '[name] and [value].'},
    {'q': 'What annotation is required?', 'a': 'Use ["required"].'},
]


class QAIndexParsingTests(unittest.TestCase):
    def test_json_with_brackets_and_escaped_quotes(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import _parse_qa_pairs

        expected = [(pair['q'], pair['a']) for pair in PAIRS]
        for response in (
            json.dumps(PAIRS),
            f'Here are the [generated] pairs:\n```json\n{json.dumps(PAIRS)}\n```',
        ):
            with self.subTest(response=response):
                self.assertEqual(_parse_qa_pairs(response), expected)

    def test_invalid_opening_array_does_not_hide_a_later_answer(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import _parse_qa_pairs

        response = '[invalid]\n[{"q": "Which color?", "a": "Blue"}]'
        self.assertEqual(
            _parse_qa_pairs(response),
            [('Which color?', 'Blue')],
            'invalid opening array hid the final QA pair',
        )

    def test_ignore_reasoning_before_json_and_text_fallback(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import _parse_qa_pairs

        draft = '<think>\n[{"q":"draft","a":"red"}]\n</think>\n'
        final = 'Use <think>examples</think> or <think> literally.'
        for response, expected in (
            (draft + json.dumps([{'q': 'Tags?', 'a': final}]), [('Tags?', final)]),
            (draft + '<think>second draft</think>\nQ: Color?\nA: Blue.', [('Color?', 'Blue.')]),
            ('<think>\nQ: Draft?\nA: Red.\n</think>', []),
            ('<think>\n[{"q":"draft","a":"red"}]', []),
        ):
            with self.subTest(response=response):
                self.assertEqual(_parse_qa_pairs(response), expected)

    def test_invalid_json_items_do_not_discard_valid_text_pairs(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import _parse_qa_pairs

        mixed = [
            {'q': 'First valid question', 'a': 'First valid answer'},
            None,
            {'q': None, 'a': 'Not a question'},
            {'q': 'Missing text', 'a': {'text': 'not a string'}},
            {'q': ' ', 'a': 'Empty question'},
            {'q': 'Last valid question', 'a': 'Last valid answer'},
        ]
        self.assertEqual(
            _parse_qa_pairs(json.dumps(mixed)),
            [
                ('First valid question', 'First valid answer'),
                ('Last valid question', 'Last valid answer'),
            ],
        )

    def test_fallback_and_no_valid_pairs(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import _parse_qa_pairs

        self.assertEqual(
            _parse_qa_pairs('Q: Which field?\nA: [name].\nQ: Required?\nA: Yes.'),
            [('Which field?', '[name].'), ('Required?', 'Yes.')],
            'text fallback lost a QA pair or retained the question marker',
        )
        self.assertEqual(_parse_qa_pairs('No Q&A available'), [])


class QAIndexIngestionTests(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_uses_configured_or_default_question_count(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import QAStrategy

        # A fixed model reply cannot tell us how many questions the strategy requested.
        for settings, expected in [({}, 1), ({'questions_per_chunk': 3}, 3)]:
            model = AsyncMock(return_value=SimpleNamespace(content=json.dumps(PAIRS)))
            async for _ in QAStrategy().build_chunks_and_metadata(
                'Blue is a color.',
                'doc',
                'colors.txt',
                {'qa_llm_model_uuid': 'stub', **settings},
                SimpleNamespace(invoke_llm=model),
            ):
                pass
            model.assert_awaited_once()
            _, (message,) = model.await_args.args
            self.assertEqual(message.role, 'user')
            self.assertIn(f'generate {expected} question-answer pairs', message.content, 'wrong QA question count')
            self.assertIn(f'Output exactly {expected} pairs', message.content, 'inconsistent QA output count')

    async def test_bracketed_answers_become_index_rows(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import QAStrategy

        source = '[name] and [value] are supported. Use [required].'
        draft = '<think>\n[{"q":"draft","a":"unverified"}]\n</think>\n'
        model = AsyncMock(return_value=SimpleNamespace(content=draft + json.dumps(PAIRS)))
        plugin = SimpleNamespace(invoke_llm=model)
        batches = [
            batch
            async for batch in QAStrategy().build_chunks_and_metadata(
                source,
                'doc',
                'schema.txt',
                {'qa_llm_model_uuid': 'stub', 'chunk_size': 512, 'questions_per_chunk': 2},
                plugin,
            )
        ]
        model.assert_awaited_once()
        self.assertEqual(len(batches), 1)
        questions, ids, metadata = batches[0]
        self.assertEqual(questions, [pair['q'] for pair in PAIRS])
        self.assertEqual(ids, ['doc_0_qa0', 'doc_0_qa1'])
        self.assertEqual([row['answer'] for row in metadata], [pair['a'] for pair in PAIRS])
        self.assertEqual([row['text'] for row in metadata], [pair['a'] for pair in PAIRS])
        self.assertTrue(all(row['source_chunk'] == source for row in metadata))

    async def test_unrelated_array_and_multiple_questions_preserve_sources(self):
        install_stubs()
        from components.knowledge_engine.strategies.qa import QAStrategy

        chunks = ['abcd', 'efgh']
        replies = [
            SimpleNamespace(content='References: [17,21]\n' + json.dumps([
                {'q': f'first {text}?', 'a': text[0]},
                {'q': f'last {text}?', 'a': text[-1]},
            ]))
            for text in chunks
        ]
        plugin = SimpleNamespace(invoke_llm=AsyncMock(side_effect=replies))
        batches = [
            batch
            async for batch in QAStrategy().build_chunks_and_metadata(
                ''.join(chunks), 'doc', 'notes.txt',
                {'qa_llm_model_uuid': 'stub', 'chunk_size': 4, 'overlap': 0, 'questions_per_chunk': 2},
                plugin,
            )
        ]
        self.assertEqual(len(batches), 2, 'unrelated JSON array hid the QA pairs')
        for index, (questions, ids, rows) in enumerate(batches):
            text = chunks[index]
            self.assertEqual(questions, [f'first {text}?', f'last {text}?'])
            self.assertEqual([row['chunk_index'] for row in rows], [index, index], 'wrong source chunk')
            self.assertEqual([row['qa_index'] for row in rows], [0, 1])
            self.assertEqual([row['text'] for row in rows], [text[0], text[-1]])
            self.assertEqual([row['source_chunk'] for row in rows], [text, text])
        self.assertEqual(len({key for _, ids, _ in batches for key in ids}), 4)
