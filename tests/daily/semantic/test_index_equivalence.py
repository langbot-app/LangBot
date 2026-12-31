"""Compare the reader-visible result of a point edit with a clean publication."""

from hypothesis import example, given, strategies as st
import pytest

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.knowledge_storage import EDITOR, KB, RUN, library, paragraph, source
from tests.daily.semantic.test_knowledge import _executor, _message

pytestmark = pytest.mark.daily_semantic


async def _published_view(tags, window, *, incremental):
    async with library() as (service, runtime):
        # The point edit changes the number of passages before the citation.
        initial = ['replace', 'pickup', 'terminal'] if incremental else [*tags, 'pickup', 'terminal']
        key = (await service.create_document(EDITOR, KB, 'Guide', source(initial)))['file_id']
        if incremental:
            await service.edit_document(EDITOR, KB, key, 1, paragraph('replace'), source(tags))

        async def search(kb_id, query_text, top_k):
            return await service.retrieve_knowledge_base(
                EDITOR, kb_id, query_text, {'top_k': top_k, 'context_window': window}
            )

        async def read(kb_id, **selection):
            assert kb_id == KB
            return await runtime.read_passages(RUN, **selection)

        agent = _executor([KB], 4096, retrieve=search, read=read)
        result = await _message(agent, 'search', query_text='pickup')
        (hit,) = result['results']
        assert not result['failed_kb_ids'] and hit['document_id'] == key
        chunks = await service.list_file_chunks(EDITOR, KB, key)
        assert chunks['total'] == len(tags) + 2
        assert chunks['items'][len(tags)]['id'] == hit['chunk_id']
        page = await _message(agent, 'read', kb_id=KB, chunk_id=hit['chunk_id'], window=window)
        assert page['document_id'] == key
        return (
            [(c['metadata']['chunk_index'], c['document'].strip()) for c in chunks['items']],
            [(item['position'], item['text'].strip()) for item in page['items']],
            [line for line in hit['text'].splitlines() if line.startswith('catalog ')],
        )


@pytest.mark.contract('semantic_index_edit_equivalence')
@semantic_examples
@given(tags=st.lists(st.integers(0, 3), min_size=2, max_size=5), window=st.integers(1, 3))
@example(tags=[1, 0, 1, 1], window=2)
async def test_passage_edit_and_fresh_publication_agree_on_citations_and_neighbors(tags, window):
    direct = await _published_view(tags, window, incremental=False)
    edited = await _published_view(tags, window, incremental=True)
    passages = list(enumerate(map(paragraph, [*tags, 'pickup', 'terminal'])))
    neighbors = passages[max(0, len(tags) - window) :]
    assert direct == (passages, neighbors, [text for _, text in neighbors])
    assert edited == direct
