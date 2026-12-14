"""Exercise scoped revision history and atomic publication through the normal HTTP and application APIs."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from langbot.pkg.api.application import ApplicationAPIException
from langbot.pkg.api.authz import Permission
from langbot.pkg.api.http.controller.groups.knowledge.base import KnowledgeBaseRouterGroup
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.api.http.service.knowledge_documents import DocumentConflict, DocumentIndexError
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase, KnowledgeFileVersion
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from tests.integration.storage.test_artifacts import artifact_replicas, persistence_case, replicas  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def documents(artifact_replicas):  # noqa: F811
    case = artifact_replicas
    ap, kb_id = case.a.app, str(uuid4())
    engine = case.a.engine
    if engine.dialect.name == 'sqlite':
        # This fixture creates raw engines. Match LangBot's post-migration SQLite FK configuration.
        @sa.event.listens_for(engine.sync_engine, 'checkout')
        def enable_fk(connection, *_):
            cursor = connection.cursor()
            cursor.execute('PRAGMA foreign_keys=ON')
            cursor.close()

    await ap.persistence_mgr.execute_async(
        sa.insert(KnowledgeBase).values(
            workspace_uuid=case.context.workspace_uuid,
            uuid=kb_id,
            retrieval_mode='full_text',
            knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID,
            name='Documents',
        )
    )
    runtime = SimpleNamespace(
        stage_markdown_index=AsyncMock(side_effect=lambda *_: str(uuid4())),
        discard_markdown_index=AsyncMock(),
        publish_markdown_index=AsyncMock(),
        parse_original_markdown=AsyncMock(return_value='# Original\n'),
    )
    ap.rag_mgr = SimpleNamespace(get_knowledge_base_by_uuid=AsyncMock(return_value=runtime))
    ap.knowledge_service = KnowledgeService(ap)
    await KnowledgeBaseRouterGroup(ap, case.a.client.app).initialize()
    return SimpleNamespace(
        ap=ap,
        client=case.a.client,
        headers=case.headers,
        context=case.context,
        runtime=runtime,
        kb_id=kb_id,
        url=f'/api/v1/knowledge/bases/{kb_id}',
    )


async def test_version_contract_permissions_and_cascade(documents):
    d = documents
    create = await d.client.post(d.url + '/documents', json={'name': 'draft', 'markdown': ''}, headers=d.headers)
    assert create.status_code == 200, await create.get_data(as_text=True)
    first = (await create.get_json())['data']
    assert first['version'] == 1 and first['markdown'] == ''
    file_id = first['file_id']
    path = d.url + '/files/' + file_id
    for bad_version in (True, '1', 0):
        bad = await d.client.put(
            path + '/document', json={'expected_version': bad_version, 'markdown': 'x'}, headers=d.headers
        )
        assert bad.status_code == 400

    with pytest.raises(ApplicationAPIException) as oversized:
        await d.ap.application_api.execute(
            'knowledge.document.save',
            d.context,
            {
                'kb_uuid': d.kb_id,
                'file_id': file_id,
                'expected_version': 1,
                'markdown': '界' * (4 * 1024 * 1024 // 3 + 1),
            },
        )
    assert oversized.value.error.status_code == 413
    d.runtime.stage_markdown_index.assert_awaited_once()

    viewer = replace(
        d.context, workspace=replace(d.context.workspace, permissions=frozenset({Permission.RESOURCE_VIEW.value}))
    )
    await d.ap.application_api.execute('knowledge.document.get', viewer, {'kb_uuid': d.kb_id, 'file_id': file_id})
    with pytest.raises(ApplicationAPIException) as forbidden:
        await d.ap.application_api.execute(
            'knowledge.document.save',
            viewer,
            {
                'kb_uuid': d.kb_id,
                'file_id': file_id,
                'expected_version': 1,
                'markdown': 'x',
            },
        )
    assert forbidden.value.error.status_code == 403
    saved = await d.client.put(
        path + '/document', headers=d.headers, json={'expected_version': 1, 'markdown': '# New\n'}
    )
    assert saved.status_code == 200 and (await saved.get_json())['data']['version'] == 2
    stale = await d.client.post(path + '/versions/1/restore', headers=d.headers, json={'expected_version': 1})
    assert stale.status_code == 409
    restored = await d.client.post(path + '/versions/1/restore', headers=d.headers, json={'expected_version': 2})
    result = (await restored.get_json())['data']
    assert result == {**first, 'version': 3, 'created_at': result['created_at']}
    versions = await d.client.get(path + '/versions', headers=d.headers)
    history = (await versions.get_json())['data']['versions']
    assert [v['version'] for v in history] == [3, 2, 1]
    assert result['created_at'] == history[0]['created_at']
    assert first['created_at'] == history[-1]['created_at']
    old = await d.client.get(path + '/versions/2', headers=d.headers)
    assert (await old.get_json())['data']['markdown'] == '# New\n'
    assert (await d.client.get(path + '/versions/100', headers=d.headers)).status_code == 404
    await d.ap.persistence_mgr.execute_async(sa.delete(KnowledgeBase).where(KnowledgeBase.uuid == d.kb_id))
    assert not (
        await d.ap.persistence_mgr.execute_async(
            sa.select(KnowledgeFileVersion.version).where(KnowledgeFileVersion.file_id == file_id)
        )
    ).all()


async def test_failed_and_concurrent_edit_never_overwrite_a_published_revision(documents):
    d = documents
    service = d.ap.knowledge_service
    doc = await service.create_document(d.context, d.kb_id, 'guide.md', 'old')
    key = (d.context, d.kb_id, doc['file_id'])
    d.runtime.publish_markdown_index.side_effect = RuntimeError('simulate publish failure')
    with pytest.raises(DocumentIndexError):
        await service.save_document(*key, 1, 'discard me')
    assert await service.read_document(*key) == doc
    d.runtime.discard_markdown_index.assert_awaited_once()

    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def stage(*_):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
        await release.wait()
        return str(uuid4())

    d.runtime.publish_markdown_index.side_effect = None
    d.runtime.stage_markdown_index.side_effect = stage
    writers = [asyncio.create_task(service.save_document(*key, 1, text)) for text in ('A', 'B')]
    await asyncio.wait_for(entered.wait(), 5)
    release.set()
    results = await asyncio.gather(*writers, return_exceptions=True)
    assert sum(isinstance(result, DocumentConflict) for result in results) == 1
    winner = next(result for result in results if isinstance(result, dict))
    assert await service.read_document(*key) == winner
    d.runtime.publish_markdown_index.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await service.save_document(*key, 2, 'cancel')
    assert await service.read_document(*key) == winner
    assert (
        d.runtime.discard_markdown_index.await_count == 4
    )  # failed publication, winner's old index, loser, cancellation


async def test_original_backed_document_preserves_first_snapshot(documents):
    d = documents
    artifact = await d.ap.artifact_service.create(d.context, 'original.pdf', b'%PDF-1.4\n', 'application/pdf')
    file_id = str(uuid4())
    await d.ap.persistence_mgr.execute_async(
        sa.insert(File).values(
            uuid=file_id,
            kb_id=d.kb_id,
            workspace_uuid=d.context.workspace_uuid,
            file_name='original.pdf',
            extension='pdf',
            artifact_id=artifact['id'],
            status='completed',
        )
    )
    key = (d.context, d.kb_id, file_id)
    service = d.ap.knowledge_service
    assert (await service.read_document(*key))['markdown'] == '# Original\n'
    d.runtime.parse_original_markdown.side_effect = AssertionError('The initial snapshot must be immutable')
    await service.save_document(*key, 1, '# Correction\n')
    assert (await service.read_document_version(*key, 1))['markdown'] == '# Original\n'
    assert (await d.ap.artifact_service.read(d.context, artifact['id']))['content'] == b'%PDF-1.4\n'
    await d.ap.persistence_mgr.execute_async(sa.delete(File).where(File.uuid == file_id))
    assert not (
        await d.ap.persistence_mgr.execute_async(
            sa.select(KnowledgeFileVersion.version).where(KnowledgeFileVersion.file_id == file_id)
        )
    ).all()


async def test_vector_index_api_permissions_idempotence_and_task_admission(documents, monkeypatch):
    from langbot.pkg.core.errors import TaskCapacityError
    from langbot.pkg.rag.knowledge import vector_index
    from unittest.mock import Mock

    d = documents
    path = d.url + '/vector-index'
    response = await d.client.get(path, headers=d.headers)
    state = (await response.get_json())['data']
    assert response.status_code == 200 and state['status'] == 'idle' and state['enabled'] is False
    assert 'no-store' in response.headers['Cache-Control']

    viewer = replace(
        d.context, workspace=replace(d.context.workspace, permissions=frozenset({Permission.RESOURCE_VIEW.value}))
    )
    with pytest.raises(ApplicationAPIException) as denied:
        await d.ap.application_api.execute('knowledge.vector_index.set', viewer, {'kb_uuid': d.kb_id, 'enabled': False})
    assert denied.value.error.status_code == 403
    invalid = await d.client.put(path, headers=d.headers, json={'enabled': 'false'})
    assert invalid.status_code == 400

    d.ap.task_mgr = SimpleNamespace(create_user_task=Mock(side_effect=TaskCapacityError('capacity reached')))
    response = await d.client.put(path, headers=d.headers, json={'enabled': False})
    assert response.status_code == 200
    d.ap.task_mgr.create_user_task.assert_not_called()

    monkeypatch.setattr(vector_index, 'prepare', AsyncMock(return_value=(state, 'claimed')))
    failure = AsyncMock()
    monkeypatch.setattr(vector_index, 'fail', failure)
    response = await d.client.put(path, headers=d.headers, json={'enabled': True, 'embedding_model_uuid': 'embed'})
    assert response.status_code == 429
    assert failure.await_args.args[1].workspace_uuid == d.context.workspace_uuid
    assert failure.await_args.args[2:] == (d.kb_id, 'claimed')
    assert d.ap.task_mgr.create_user_task.call_args.kwargs['workspace_uuid'] == d.context.workspace_uuid


async def test_active_vector_task_fences_knowledge_settings_and_deletion(documents):
    from langbot.pkg.rag.knowledge.vector_index import VectorIndexConflict

    d = documents
    kb = {'uuid': d.kb_id, 'workspace_uuid': d.context.workspace_uuid, 'name': 'Documents', 'initialized': True}
    d.ap.rag_mgr.get_knowledge_base_details = AsyncMock(return_value=kb)
    d.ap.rag_mgr.get_knowledge_base_by_uuid = AsyncMock(return_value=None)
    await d.ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == d.kb_id).values(vector_operation=str(uuid4()))
    )
    with pytest.raises(VectorIndexConflict):
        await d.ap.knowledge_service.update_knowledge_base(d.context, d.kb_id, {'name': 'Changed'})
    with pytest.raises(VectorIndexConflict):
        await d.ap.knowledge_service.delete_knowledge_base(d.context, d.kb_id)
    row = (
        await d.ap.persistence_mgr.execute_async(
            sa.select(KnowledgeBase.name, KnowledgeBase.deleting).where(KnowledgeBase.uuid == d.kb_id)
        )
    ).one()
    assert row.name == 'Documents' and row.deleting is False

