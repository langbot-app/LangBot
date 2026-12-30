"""Track a published LangRAG library through settings, index and deletion changes."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.entity.persistence.rag import Chunk, KnowledgeTextChunk
from langbot.pkg.rag.knowledge import vector_index
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.knowledge_storage import EDITOR, KB, RUN, library, paragraph, source

pytestmark = pytest.mark.daily_semantic


def _attach_catalog(service):
    connector = service.ap.plugin_connector
    connector.is_enable_plugin = True
    connector.list_knowledge_engines = AsyncMock(return_value=[{'plugin_id': LANGRAG_PLUGIN_ID}])
    return connector


@pytest.mark.contract('semantic_library_retrieval_settings')
@semantic_examples
@given(count=st.integers(3, 8), limits=st.lists(st.integers(1, 7), min_size=1, max_size=3), override=st.integers(1, 8))
@example(count=4, limits=[1, 3], override=2)
@example(count=3, limits=[7, 2], override=1)
async def test_saved_top_k_reaches_warm_readers_without_leaking_request_overrides(count, limits, override):
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'library.db'
        async with library(path) as (writer, _), library(path) as (reader, _):
            _attach_catalog(writer)
            _attach_catalog(reader)
            await writer.create_document(EDITOR, KB, 'Guide', source(range(count)))
            hits = await reader.retrieve_knowledge_base(EDITOR, KB, 'catalog')
            assert len(hits) == min(5, count)
            revision = (await writer.get_knowledge_base(EDITOR, KB))['config_revision']
            for limit in limits:
                update = {'retrieval_settings': {'top_k': limit}}
                current = await writer.update_knowledge_base(EDITOR, KB, update, expected_revision=revision)
                assert current and current != revision
                with pytest.raises(ConfigConflict):
                    await reader.update_knowledge_base(EDITOR, KB, {'name': 'Stale'}, expected_revision=revision)
                revision = current
                temporary = await reader.retrieve_knowledge_base(EDITOR, KB, 'catalog', {'top_k': override})
                assert len(temporary) == min(override, count)
                for service in (writer, reader):
                    saved = await service.retrieve_knowledge_base(EDITOR, KB, 'catalog')
                    assert len(saved) == min(limit, count)


tags = st.lists(st.integers(0, 9), min_size=1, max_size=5)


@pytest.mark.contract('semantic_library_vector_rebuild')
@semantic_examples
@given(before=tags, after=tags, failure=st.sampled_from(['embedding', 'write']))
@example(before=[1, 2], after=[1, 1, 2], failure='write')
@example(before=[1, 3], after=[0], failure='embedding')
async def test_vector_retry_indexes_only_the_revised_passages_and_preserves_history(before, after, failure):
    async with library() as (service, runtime):
        app = service.ap
        app.event_loop = asyncio.get_running_loop()
        app.instance_config = SimpleNamespace(data={})
        app.task_mgr = AsyncTaskManager(app)
        file_id = (await service.create_document(EDITOR, KB, 'Guide', source(before)))['file_id']
        physical = {}

        async def clear(context, kb_id):
            assert (context, kb_id) == (RUN, KB)
            physical.clear()

        async def write(*, execution_context, knowledge_base_uuid, vectors, ids, metadata):
            assert (execution_context, knowledge_base_uuid) == (RUN, KB)
            assert len(set(ids)) == len(vectors)
            physical.update((item['uuid'], vector) for item, vector in zip(metadata, vectors, strict=True))
            if failure == 'write':
                raise TimeoutError('lost vector acknowledgement')

        async def embed(model, texts, *, execution_context):
            assert execution_context == RUN
            if failure == 'embedding':
                return []
            # Encode the input tag, so a retry cannot silently reuse stale text.
            return [[float(text.split()[1]), 1.0] for text in texts]

        model = SimpleNamespace(provider=SimpleNamespace(invoke_embedding=embed))
        app.vector_db_mgr = SimpleNamespace(enabled=True, delete_collection=clear, upsert=write)
        with patch.object(vector_index.capabilities, 'embedding_model', return_value=model):
            await service.set_vector_index(EDITOR, KB, True, 'embed')
            with pytest.raises(TimeoutError if failure == 'write' else ValueError):
                await app.task_mgr.get_all_tasks()[-1].task
            failed = await service.get_vector_index(EDITOR, KB)
            assert failed['status'] == 'failed' and not failed['enabled']
            assert not physical
            assert len(await service.retrieve_knowledge_base(EDITOR, KB, 'catalog')) == len(before)

            # Edits made while only full-text search is available must win.
            await service.save_document(EDITOR, KB, file_id, 1, source(after))
            pages = await runtime.read_passages(RUN, document_id=file_id, limit=10)
            expected = {page['chunk_id']: [float(tag), 1.0] for page, tag in zip(pages['items'], after, strict=True)}
            failure = None
            await service.set_vector_index(EDITOR, KB, True, 'embed')
            await app.task_mgr.get_all_tasks()[-1].task
            active = await service.get_vector_index(EDITOR, KB)
            assert active['enabled'] and active['processed'] == active['total'] == len(after)
            assert physical == expected
            await service.set_vector_index(EDITOR, KB, False)
            await app.task_mgr.get_all_tasks()[-1].task

        assert not physical
        assert not (await service.get_vector_index(EDITOR, KB))['enabled']
        hits = await service.retrieve_knowledge_base(EDITOR, KB, 'catalog')
        assert {hit['id'] for hit in hits} == set(expected)
        for version, edition in enumerate((before, after), 1):
            snapshot = await service.read_document_version(EDITOR, KB, file_id, version)
            assert snapshot['markdown'] == source(edition)


@pytest.mark.contract('semantic_library_replacement')
@semantic_examples
@given(old=tags, incoming=tags, replacement=tags, retry=st.booleans())
@example(old=[1], incoming=[2], replacement=[2], retry=True)
@example(old=[2, 2], incoming=[2, 3], replacement=[1], retry=False)
async def test_late_index_reply_cannot_cross_a_delete_and_recreate_with_the_same_name(
    old, incoming, replacement, retry
):
    async with library() as (service, _):
        app = service.ap
        async with app.persistence_mgr.db.get_engine().begin() as conn:
            await conn.run_sync(Chunk.__table__.create)
        connector = _attach_catalog(service)
        connector.rag_on_kb_create = AsyncMock()
        connector.rag_on_kb_delete = AsyncMock()
        old_file = (await service.create_document(EDITOR, KB, 'Guide', source(old)))['file_id']
        ingest = connector.call_rag_ingest

        async def retire_before_reply(*args):
            result = await ingest(*args)
            connector.call_rag_ingest = ingest
            # Simulate a lost cleanup acknowledgement while the editor is waiting.
            if retry:
                connector.rag_on_kb_delete.side_effect = TimeoutError('lost cleanup acknowledgement')
                with pytest.raises(TimeoutError, match='lost cleanup'):
                    await service.delete_knowledge_base(EDITOR, KB)
                connector.rag_on_kb_delete.side_effect = None
                with pytest.raises(WorkspaceNotFoundError):
                    await service.rename_file(EDITOR, KB, old_file, 'Renamed.md')
            await service.delete_knowledge_base(EDITOR, KB)
            fresh = await app.rag_mgr.create_knowledge_base(
                EDITOR, 'Library', LANGRAG_PLUGIN_ID, {'chunk_size': 96, 'overlap': 0}
            )
            await service.create_document(EDITOR, fresh.uuid, 'Guide', source(replacement))
            return result

        connector.call_rag_ingest = retire_before_reply
        with pytest.raises(WorkspaceNotFoundError):
            await service.save_document(EDITOR, KB, old_file, 1, source(incoming))
        assert connector.rag_on_kb_delete.await_count == 1 + int(retry)
        connector.rag_on_kb_delete.assert_awaited_with(LANGRAG_PLUGIN_ID, KB)
        with pytest.raises(WorkspaceNotFoundError):
            await service.retrieve_knowledge_base(EDITOR, KB, 'catalog')
        (summary,) = await service.get_knowledge_base_summaries(EDITOR)
        new_id = summary['uuid']
        assert new_id != KB and summary['name'] == 'Library'
        (file,) = await service.get_files_by_knowledge_base(EDITOR, new_id)
        assert file['uuid'] != old_file
        current = await service.read_document(EDITOR, new_id, file['uuid'])
        assert (current['version'], current['markdown']) == (1, source(replacement))
        hits = await service.retrieve_knowledge_base(EDITOR, new_id, 'catalog')
        assert sorted((hit['metadata']['chunk_index'], hit['content'][0]['text'].strip()) for hit in hits) == list(
            enumerate(map(paragraph, replacement))
        )
        rows = await app.persistence_mgr.execute_async(sa.select(KnowledgeTextChunk.kb_id))
        assert list(rows.scalars()) == [new_id] * len(replacement)
