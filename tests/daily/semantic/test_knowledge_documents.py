"""Round-trip edited Markdown through Core, LangRAG, SQLite FTS5 and LocalAgent."""

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.knowledge_storage import EDITOR, KB, RUN, library, paragraph, source
from langbot.pkg.api.http.service.knowledge_documents import DocumentConflict, DocumentIndexError
from langbot.pkg.entity.persistence.rag import KnowledgeTextChunk
from tests.daily.semantic.test_knowledge import _executor, _message

pytestmark = pytest.mark.daily_semantic


async def _visible(service, runtime, file_id, version, tags):
    current = await service.read_document(EDITOR, KB, file_id)
    assert (current['version'], current['markdown']) == (version, source(tags))
    expected = list(map(paragraph, tags))
    passages = await runtime.read_passages(RUN, document_id=file_id, limit=10)
    assert [(p['position'], p['text'].strip()) for p in passages['items']] == list(enumerate(expected))
    hits = await service.retrieve_knowledge_base(EDITOR, KB, 'catalog', {'top_k': 10})
    actual = sorted(
        (h['metadata']['chunk_index'], h['id'], h['metadata']['file_id'], h['content'][0]['text'].strip()) for h in hits
    )
    assert actual == [(i, p['chunk_id'], file_id, expected[i]) for i, p in enumerate(passages['items'])]


editions = st.lists(st.integers(0, 6), max_size=6)


@pytest.mark.contract('semantic_document_restore_search')
@semantic_examples
@given(first=editions, second=editions, third=editions, restore=st.integers(1, 3))
@example(first=[0, 1, 0, 2], second=[1, 0, 0, 2], third=[], restore=1)
@example(first=[], second=[2, 1, 3], third=[0, 2, 1, 3], restore=2)
async def test_restoring_a_revision_republishes_its_passages_before_history_eviction(first, second, third, restore):
    async with library() as (service, runtime):
        document = await service.create_document(EDITOR, KB, 'Guide', source(first))
        file_id = document['file_id']
        for previous, tags in enumerate([second, third], 1):
            await service.save_document(EDITOR, KB, file_id, previous, source(tags))
            await _visible(service, runtime, file_id, previous + 1, tags)
        editions = [first, second, third]
        target = editions[restore - 1]
        await service.restore_document_version(EDITOR, KB, file_id, restore, expected_version=3)
        await _visible(service, runtime, file_id, 4, target)
        history = await service.list_document_versions(EDITOR, KB, file_id)
        assert [row['version'] for row in history['versions']] == [4, 3, 2]
        for number, tags in enumerate([second, third, target], 2):
            snapshot = await service.read_document_version(EDITOR, KB, file_id, number)
            assert snapshot['markdown'] == source(tags)


@pytest.mark.contract('semantic_document_staged_write')
@semantic_examples
@given(original=editions, other=st.one_of(st.none(), editions), draft=editions)
@example(original=[2, 1], other=[], draft=[1, 2])
@example(original=[3], other=None, draft=[3])
async def test_a_late_index_response_cannot_publish_over_a_winner_or_leak_chunks(original, other, draft):
    async with library() as (service, runtime):
        document = await service.create_document(EDITOR, KB, 'Guide', source(original))
        file_id = document['file_id']
        connector = service.ap.plugin_connector
        ingest = connector.call_rag_ingest
        attempt = ['pending', *draft]

        async def delayed_reply(*args):
            result = await ingest(*args)
            connector.call_rag_ingest = ingest
            # A real staged batch exists, but the editor has not received its acknowledgement.
            await _visible(service, runtime, file_id, 1, original)
            if other is None:
                raise TimeoutError('lost index acknowledgement')
            await service.save_document(EDITOR, KB, file_id, 1, source(other))
            return result

        connector.call_rag_ingest = delayed_reply
        with pytest.raises(DocumentIndexError if other is None else DocumentConflict) as failure:
            await service.save_document(EDITOR, KB, file_id, 1, source(attempt))
        if other is None:
            assert isinstance(failure.value.__cause__, TimeoutError)
        version, winner = (1, original) if other is None else (2, other)
        await _visible(service, runtime, file_id, version, winner)
        rows = await service.ap.persistence_mgr.execute_async(sa.select(KnowledgeTextChunk.document_id))
        assert list(rows.scalars()) == [file_id] * len(winner)
        await service.save_document(EDITOR, KB, file_id, version, source(attempt))
        await _visible(service, runtime, file_id, version + 1, attempt)


@pytest.mark.contract('semantic_document_agent_citations')
@semantic_examples
@given(
    before=editions,
    shift=st.integers(1, 2),
    window=st.integers(1, 3),
    name=st.sampled_from(['线路', 'Café', 'New guide']),
)
@example(before=[1, 1, 2], shift=2, window=3, name='线路')
async def test_renamed_and_reordered_hits_keep_their_agent_citation_and_neighbors(before, shift, window, name):
    async with library() as (service, runtime):
        original = [*before, 'pickup', 'terminal']
        current = ['extra'] * shift + original
        document = await service.create_document(EDITOR, KB, 'Guide', source(original))
        file_id = document['file_id']
        await service.save_document(EDITOR, KB, file_id, 1, source(current))
        await service.rename_file(EDITOR, KB, file_id, name + '.md')

        async def search(kb_id, query_text, top_k):
            return await service.retrieve_knowledge_base(
                EDITOR, kb_id, query_text, {'top_k': top_k, 'context_window': window}
            )

        async def read(kb_id, **selection):
            assert kb_id == KB
            return await runtime.read_passages(RUN, **selection)

        agent = _executor([KB], 4096, retrieve=search, read=read)
        response = await _message(agent, 'search', query_text='pickup')
        assert not response['failed_kb_ids']
        (hit,) = response['results']
        assert (hit['kb_id'], hit['document_id'], hit['document_name']) == (KB, file_id, name + '.md')
        page = await _message(agent, 'read', kb_id=KB, chunk_id=hit['chunk_id'], window=window)
        assert page['document_id'] == file_id
        anchor = current.index('pickup')
        start = max(0, anchor - window)
        expected = list(map(paragraph, current[start:]))
        assert [line for line in hit['text'].splitlines() if line.startswith('catalog ')] == expected
        assert [(p['position'], p['text'].strip()) for p in page['items']] == list(enumerate(expected, start))
        assert page['items'][anchor - start]['chunk_id'] == hit['chunk_id']
