"""Round-trip edited Markdown through Core, LangRAG, SQLite FTS5 and LocalAgent."""

from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.rag import IngestionContext, RetrievalContext
import pytest
import sqlalchemy as sa

from benchmarks.state_fixture import attach_installation_state
from components.knowledge_engine.langrag import LangRAG
from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.api.http.service.knowledge_documents import DocumentConflict, DocumentIndexError
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.rag import (
    File,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeFileVersion,
    KnowledgeTextChunk,
)
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.alembic_runner import ensure_sqlite_knowledge_fts
from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.daily.semantic.test_knowledge import _executor, _message

pytestmark = pytest.mark.daily_semantic
EDITOR = RequestContext(
    instance_uuid='local',
    placement_generation=1,
    request_id='edit',
    auth_type='user-token',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
    workspace=WorkspaceContext('studio', None, 'owner', permissions_for_role('owner')),
)
RUN = ExecutionContext.from_request(EDITOR)
KB = 'library'


@asynccontextmanager
async def _library():
    tables = (
        User,
        Workspace,
        Artifact,
        ArtifactReference,
        KnowledgeBase,
        File,
        KnowledgeFileVersion,
        KnowledgeDocument,
        KnowledgeTextChunk,
    )
    async with storage(*tables) as db:
        async with db.db.get_engine().begin() as conn:
            await conn.exec_driver_sql('PRAGMA foreign_keys=ON')
            assert await conn.run_sync(ensure_sqlite_knowledge_fts)
        await db.execute_async(
            sa.insert(Workspace).values(
                uuid=RUN.workspace_uuid, instance_uuid=RUN.instance_uuid, name='Studio', slug='studio'
            )
        )
        settings = dict(
            uuid=KB,
            workspace_uuid=RUN.workspace_uuid,
            name='Library',
            collection_id='collection',
            retrieval_mode='full_text',
            knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID,
            creation_settings={'enable_vision': False, 'chunk_size': 96, 'overlap': 0},
        )
        await db.execute_async(sa.insert(KnowledgeBase).values(**settings))
        app = SimpleNamespace(
            persistence_mgr=db,
            logger=Mock(),
            workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=RUN)),
        )
        host = app.rag_runtime_service = RAGRuntimeService(app)
        runtime = RuntimeKnowledgeBase(app, KnowledgeBase(**settings), RUN)
        app.rag_mgr = SimpleNamespace(get_knowledge_base_by_uuid=AsyncMock(return_value=runtime))

        # Replace only the plugin transport. Exercise the SDK payloads and the real
        # indexing, publication, query and neighbor lookup paths on both sides.
        async def vector_list(**kwargs):
            items, total = await host.vector_list(RUN, plugin_id=LANGRAG_PLUGIN_ID, **kwargs)
            return {'items': items, 'total': total}

        engine = LangRAG()
        engine.plugin = await attach_installation_state(
            SimpleNamespace(
                vector_upsert=partial(host.vector_upsert, RUN, plugin_id=LANGRAG_PLUGIN_ID),
                vector_search=partial(host.vector_search, RUN),
                vector_list=vector_list,
            )
        )

        async def ingest(plugin_id, request):
            assert plugin_id == LANGRAG_PLUGIN_ID
            result = await engine.ingest(IngestionContext.model_validate(request))
            return result.model_dump(mode='json')

        async def retrieve(plugin_id, request, *, context):
            assert plugin_id == LANGRAG_PLUGIN_ID and context == RUN
            result = await engine.retrieve(RetrievalContext.model_validate(request))
            return result.model_dump(mode='json')

        app.plugin_connector = SimpleNamespace(
            require_workspace_context=AsyncMock(return_value=RUN),
            call_rag_ingest=ingest,
            call_rag_retrieve=retrieve,
        )
        yield KnowledgeService(app), runtime


# Each plain Markdown paragraph fits a single chunk. No pair fits together.
def _paragraph(tag):
    return f'catalog {tag} ' + 'rail delivery schedule for the west depot in May'


def _source(tags):
    return '\n\n'.join(map(_paragraph, tags))


async def _visible(service, runtime, file_id, version, tags):
    current = await service.read_document(EDITOR, KB, file_id)
    assert (current['version'], current['markdown']) == (version, _source(tags))
    expected = list(map(_paragraph, tags))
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
    async with _library() as (service, runtime):
        document = await service.create_document(EDITOR, KB, 'Guide', _source(first))
        file_id = document['file_id']
        for previous, tags in enumerate([second, third], 1):
            await service.save_document(EDITOR, KB, file_id, previous, _source(tags))
            await _visible(service, runtime, file_id, previous + 1, tags)
        editions = [first, second, third]
        target = editions[restore - 1]
        await service.restore_document_version(EDITOR, KB, file_id, restore, expected_version=3)
        await _visible(service, runtime, file_id, 4, target)
        history = await service.list_document_versions(EDITOR, KB, file_id)
        assert [row['version'] for row in history['versions']] == [4, 3, 2]
        for number, tags in enumerate([second, third, target], 2):
            snapshot = await service.read_document_version(EDITOR, KB, file_id, number)
            assert snapshot['markdown'] == _source(tags)


@pytest.mark.contract('semantic_document_staged_write')
@semantic_examples
@given(original=editions, other=st.one_of(st.none(), editions), draft=editions)
@example(original=[2, 1], other=[], draft=[1, 2])
@example(original=[3], other=None, draft=[3])
async def test_a_late_index_response_cannot_publish_over_a_winner_or_leak_chunks(original, other, draft):
    async with _library() as (service, runtime):
        document = await service.create_document(EDITOR, KB, 'Guide', _source(original))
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
            await service.save_document(EDITOR, KB, file_id, 1, _source(other))
            return result

        connector.call_rag_ingest = delayed_reply
        with pytest.raises(DocumentIndexError if other is None else DocumentConflict) as failure:
            await service.save_document(EDITOR, KB, file_id, 1, _source(attempt))
        if other is None:
            assert isinstance(failure.value.__cause__, TimeoutError)
        version, winner = (1, original) if other is None else (2, other)
        await _visible(service, runtime, file_id, version, winner)
        rows = await service.ap.persistence_mgr.execute_async(sa.select(KnowledgeTextChunk.document_id))
        assert list(rows.scalars()) == [file_id] * len(winner)
        await service.save_document(EDITOR, KB, file_id, version, _source(attempt))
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
    async with _library() as (service, runtime):
        original = [*before, 'pickup', 'terminal']
        current = ['extra'] * shift + original
        document = await service.create_document(EDITOR, KB, 'Guide', _source(original))
        file_id = document['file_id']
        await service.save_document(EDITOR, KB, file_id, 1, _source(current))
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
        expected = list(map(_paragraph, current[start:]))
        assert [line for line in hit['text'].splitlines() if line.startswith('catalog ')] == expected
        assert [(p['position'], p['text'].strip()) for p in page['items']] == list(enumerate(expected, start))
        assert page['items'][anchor - start]['chunk_id'] == hit['chunk_id']
