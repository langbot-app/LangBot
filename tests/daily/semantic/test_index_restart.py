"""Reopen a real SQLite text index with a new Core manager and LangRAG worker."""

from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.knowledge_storage import EDITOR, KB, RUN, library, paragraph, source
from langbot.pkg.entity.persistence.rag import File, KnowledgeTextChunk
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.rag.knowledge.vector_index import VectorIndexConflict
from langbot.pkg.rag.service.text_store import upload_document_id
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

pytestmark = pytest.mark.daily_semantic

tags = st.lists(st.integers(0, 8), min_size=1, max_size=4)


async def _hits(service, expected):
    rows = await service.retrieve_knowledge_base(EDITOR, KB, 'catalog', {'top_k': 10})
    actual = [
        (row['metadata']['file_id'], row['metadata']['chunk_index'], row['content'][0]['text'].strip()) for row in rows
    ]
    assert sorted(actual) == sorted(
        (key, i, paragraph(value)) for key, values in expected.items() for i, value in enumerate(values)
    )
    return {(row['metadata']['file_id'], row['metadata']['chunk_index']): row['id'] for row in rows}


@pytest.mark.contract('semantic_index_delete_ack')
@semantic_examples
@given(before=tags, after=tags, lost_after_apply=st.booleans())
@example(before=[1], after=[2, 3], lost_after_apply=True)
@example(before=[1, 2], after=[1], lost_after_apply=False)
async def test_retained_document_stays_searchable_when_delete_ack_is_lost(before, after, lost_after_apply):
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'index.db'
        async with library(path) as (service, _):
            file_id = (await service.create_document(EDITOR, KB, 'Guide', source(before)))['file_id']
            await service.save_document(EDITOR, KB, file_id, 1, source(after))
            hits = await _hits(service, {file_id: after})
            connector = service.ap.plugin_connector
            delete = connector.call_rag_delete_document
            applied = []

            async def lose_ack(*args):
                if lost_after_apply:
                    applied.append(await delete(*args))
                raise ConnectionError('reply unavailable')

            connector.call_rag_delete_document = lose_ack
            with pytest.raises(RuntimeError, match='retained'):
                await service.delete_file(EDITOR, KB, file_id)
            assert applied == ([True] if lost_after_apply else [])

        async with library(path) as (service, runtime):
            retained = await service.read_document(EDITOR, KB, file_id)
            assert (retained['version'], retained['markdown']) == (2, source(after))
            assert await _hits(service, {file_id: after}) == hits
            page = await runtime.read_passages(RUN, chunk_id=hits[file_id, 0])
            assert page['document_id'] == file_id
            await service.delete_file(EDITOR, KB, file_id)
            assert not await _hits(service, {})
            with pytest.raises(WorkspaceNotFoundError):
                await service.read_document(EDITOR, KB, file_id)


@pytest.mark.contract('semantic_index_interrupted_upload')
@semantic_examples
@given(ready=tags, partial=tags, delayed_before_delete=st.booleans())
@example(ready=[3, 2], partial=[2, 3], delayed_before_delete=True)
@example(ready=[1], partial=[1], delayed_before_delete=False)
async def test_restart_reconciles_unobserved_uploads_without_publishing_late_batches(
    ready, partial, delayed_before_delete
):
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'index.db'
        upload = upload_document_id('lost')
        async with library(path) as (service, runtime):
            sibling = (await service.create_document(EDITOR, KB, 'Ready', source(ready)))['file_id']
            db = service.ap.persistence_mgr
            for key, status in [('lost', 'processing'), ('waiting', 'pending')]:
                await db.execute_async(
                    sa.insert(File).values(
                        uuid=key,
                        workspace_uuid=RUN.workspace_uuid,
                        kb_id=KB,
                        status=status,
                        file_name=key + '.md',
                    )
                )
            # The plugin commits its batch, then this Host disappears before publication.
            body = source(partial)
            result = await runtime._ingest_document(
                RUN,
                {'document_id': upload, 'filename': 'lost.md', 'file_size': len(body), 'mime_type': 'text/markdown'},
                '',
                parsed_content={'text': body},
            )
            assert result['status'] == 'completed'
            rows = await db.execute_async(sa.select(KnowledgeTextChunk.document_id))
            assert list(rows.scalars()).count(upload) == len(partial)

        async with library(path) as (service, runtime):
            db = service.ap.persistence_mgr
            rows = await db.execute_async(sa.select(File.uuid, File.status))
            assert dict(rows.all()) == {sibling: 'completed', 'lost': 'interrupted', 'waiting': 'interrupted'}
            await _hits(service, {sibling: ready})
            if not delayed_before_delete:
                await service.delete_file(EDITOR, KB, 'lost')
            with pytest.raises(WorkspaceNotFoundError):
                await service.ap.rag_runtime_service.vector_upsert(
                    RUN,
                    KB,
                    None,
                    ['late'],
                    [{'file_id': upload, 'chunk_index': len(partial)}],
                    [paragraph(9)],
                    plugin_id=LANGRAG_PLUGIN_ID,
                )
            if delayed_before_delete:
                await service.delete_file(EDITOR, KB, 'lost')
            await service.delete_file(EDITOR, KB, 'waiting')
            rows = await db.execute_async(sa.select(KnowledgeTextChunk.document_id))
            assert list(rows.scalars()) == [sibling] * len(ready)
            await _hits(service, {sibling: ready})


@pytest.mark.contract('semantic_index_stale_delete')
@semantic_examples
@given(original=tags, replacement=tags, page_size=st.integers(1, 3), late_reply=st.booleans())
@example(original=[1, 2, 2], replacement=[1, 2, 2], page_size=1, late_reply=False)
@example(original=[0], replacement=[2, 3], page_size=3, late_reply=True)
async def test_a_replayed_delete_for_a_retired_generation_cannot_erase_a_new_publication(
    original, replacement, page_size, late_reply
):
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'index.db'
        async with library(path) as (service, _):
            target = (await service.create_document(EDITOR, KB, 'West', source(original)))['file_id']
            neighbor = (await service.create_document(EDITOR, KB, 'East', source(original)))['file_id']
            old = await _hits(service, {target: original, neighbor: original})
            connector = service.ap.plugin_connector
            delete = connector.call_rag_delete_document
            requests = []

            async def hold_delete(*args):
                requests.append(args)
                if late_reply:
                    reply = await delete(*args)
                    await service.save_document(EDITOR, KB, target, 1, source(replacement))
                    return reply
                raise ConnectionError('offline')

            connector.call_rag_delete_document = hold_delete
            if late_reply:
                with pytest.raises(VectorIndexConflict, match='changed during deletion'):
                    await service.delete_file(EDITOR, KB, target)
            else:
                with pytest.raises(RuntimeError, match='retained'):
                    await service.delete_file(EDITOR, KB, target)
                await service.save_document(EDITOR, KB, target, 1, source(replacement))

        async with library(path) as (service, runtime):
            (request,) = requests
            with pytest.raises(WorkspaceNotFoundError, match='generation'):
                await service.ap.plugin_connector.call_rag_delete_document(*request)
            visible = await _hits(service, {target: replacement, neighbor: original})
            assert all(visible[neighbor, i] == old[neighbor, i] for i in range(len(original)))
            # An incremental edit may reuse an unchanged paragraph, even after a move.
            anchor = old[target, 0]
            if anchor in visible.values():
                page = await runtime.read_passages(RUN, chunk_id=anchor, window=0)
                assert page['document_id'] == target
                assert page['items'][0]['text'].strip() == paragraph(original[0])
            else:
                with pytest.raises(WorkspaceNotFoundError):
                    await runtime.read_passages(RUN, chunk_id=anchor)
            for offset in range(0, len(replacement), page_size):
                page = await runtime.read_passages(RUN, document_id=target, offset=offset, limit=page_size)
                end = min(offset + page_size, len(replacement))
                assert page['next_offset'] == (end if end < len(replacement) else None)
                assert [(p['position'], p['chunk_id'], p['text'].strip()) for p in page['items']] == [
                    (i, visible[target, i], paragraph(replacement[i])) for i in range(offset, end)
                ]
            await service.delete_file(EDITOR, KB, target)
            await _hits(service, {neighbor: original})
