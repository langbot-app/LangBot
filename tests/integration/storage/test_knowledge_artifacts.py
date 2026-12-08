"""Knowledge file consumers retain only their own authorized Artifact bindings."""

# ruff: noqa: F811
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

import pytest
import sqlalchemy as sa

from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.workflow import Workflow
from langbot.pkg.entity.persistence.artifact import ArtifactReference
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.integration.storage.test_artifacts import artifact_replicas, persistence_case, replicas  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def setup(case, replica=None, kb_id=None):
    ap = (replica or case.a).app
    ctx = ExecutionContext.from_request(case.context)
    kb = KnowledgeBase(
        uuid=kb_id or str(uuid.uuid4()),
        workspace_uuid=ctx.workspace_uuid,
        name='Artifacts',
        knowledge_engine_plugin_id='test/engine',
    )
    if kb_id is None:
        await ap.persistence_mgr.execute_async(
            sa.insert(KnowledgeBase).values(
                uuid=kb.uuid,
                workspace_uuid=ctx.workspace_uuid,
                name=kb.name,
                knowledge_engine_plugin_id='test/engine',
                initialized=True,
            )
        )
    tasks = []

    def schedule(coroutine, **kwargs):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return SimpleNamespace(id=len(tasks), task=task)

    ap.task_mgr = SimpleNamespace(create_user_task=schedule)
    ap.plugin_connector = SimpleNamespace(
        require_workspace_context=AsyncMock(side_effect=lambda context: context),
        call_rag_ingest=AsyncMock(return_value={'status': 'completed', 'document_id': 'engine-doc'}),
        call_rag_delete_document=AsyncMock(return_value=True),
        rag_on_kb_delete=AsyncMock(),
    )
    return RuntimeKnowledgeBase(ap, kb, ctx), tasks, ctx


async def rows(runtime):
    return (
        await runtime.ap.persistence_mgr.execute_async(sa.select(File).where(File.kb_id == runtime.get_uuid()))
    ).all()


async def test_two_kbs_share_artifact_and_engine_stream_is_bound(artifact_replicas):
    case = artifact_replicas
    first, tasks1, ctx = await setup(case)
    second, tasks2, _ = await setup(case, case.b)
    artifact = await case.a.app.artifact_service.create(case.context, 'guide.txt', b'knowledge source', 'text/plain')
    assert await first.store_artifact(case.context, artifact['id']) == 1
    assert await second.store_artifact(case.context, artifact['id']) == 1
    await asyncio.gather(*tasks1, *tasks2)
    a, b = (await rows(first))[0], (await rows(second))[0]
    assert a.status == b.status == 'completed'
    stream = RAGRuntimeService(first.ap)
    assert await stream.get_file_stream(ctx, f'artifact:{a.uuid}', plugin_id='test/engine') == b'knowledge source'
    for plugin in (None, 'other/engine'):
        with pytest.raises(WorkspaceNotFoundError):
            await stream.get_file_stream(ctx, f'artifact:{a.uuid}', plugin_id=plugin)
    with pytest.raises((ValueError, WorkspaceNotFoundError)):
        await stream.get_file_stream(ctx, artifact['id'], plugin_id='test/engine')
    with pytest.raises(Exception, match='in use'):
        await first.ap.artifact_service.delete(case.context, artifact['id'])
    await first.delete_file(ctx, a.uuid)
    assert (
        await RAGRuntimeService(second.ap).get_file_stream(ctx, f'artifact:{b.uuid}', plugin_id='test/engine')
        == b'knowledge source'
    )
    await second.delete_file(ctx, b.uuid)
    assert (await first.ap.artifact_service.read(case.context, artifact['id']))['content'] == b'knowledge source'
    await first.ap.artifact_service.delete(case.context, artifact['id'])


async def test_import_source_owner_and_capacity_failure_leave_no_holder(artifact_replicas):
    case = artifact_replicas
    runtime, tasks, ctx = await setup(case)
    artifact = await runtime.ap.artifact_service.create(case.context, 'guide.txt', b'bytes', 'text/plain')
    other = replace(case.context, principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=str(uuid.uuid4())))
    with pytest.raises(FileNotFoundError):
        await runtime.store_artifact(other, artifact['id'])

    def refuse(*args, **kwargs):
        raise RuntimeError('capacity refused')

    runtime.ap.task_mgr.create_user_task = refuse
    with pytest.raises(RuntimeError, match='capacity'):
        await runtime.store_artifact(case.context, artifact['id'])
    assert not await rows(runtime)
    refs = await runtime.ap.persistence_mgr.execute_async(
        sa.select(ArtifactReference).where(ArtifactReference.artifact_id == artifact['id'])
    )
    assert not refs.all()
    assert not tasks


async def test_delete_fence_survives_upstream_failure_and_blocks_other_core(artifact_replicas):
    case = artifact_replicas
    runtime, tasks, ctx = await setup(case)
    other, _, _ = await setup(case, case.b, runtime.get_uuid())
    artifact = await runtime.ap.artifact_service.create(case.context, 'guide.txt', b'bytes', 'text/plain')
    await runtime.store_artifact(case.context, artifact['id'])
    await asyncio.gather(*tasks)
    entered, release = asyncio.Event(), asyncio.Event()

    async def fail_delete(*args):
        entered.set()
        await release.wait()
        raise RuntimeError('upstream unknown')

    runtime.ap.rag_mgr = SimpleNamespace(delete_knowledge_base=fail_delete)
    service = KnowledgeService(runtime.ap)
    deletion = asyncio.create_task(service._delete_knowledge_base_records(case.context, runtime.get_uuid()))
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(ValueError, match='deletion is pending'):
        await other.store_artifact(case.context, artifact['id'])
    release.set()
    with pytest.raises(RuntimeError, match='upstream unknown'):
        await deletion
    assert len(await rows(runtime)) == 1
    with pytest.raises(Exception, match='in use'):
        await runtime.ap.artifact_service.delete(case.context, artifact['id'])
    runtime.ap.rag_mgr.delete_knowledge_base = AsyncMock()
    await service._delete_knowledge_base_records(case.context, runtime.get_uuid())
    assert not await rows(runtime)
    await runtime.ap.artifact_service.delete(case.context, artifact['id'])


async def test_http_artifact_import_envelopes_and_legacy_task_field(artifact_replicas):
    from langbot.pkg.api.http.controller.groups.knowledge.base import KnowledgeBaseRouterGroup
    from langbot.pkg.api.authz import PermissionDeniedError

    case = artifact_replicas
    service = SimpleNamespace(store_artifact=AsyncMock(return_value=42))
    case.a.app.knowledge_service = service
    await KnowledgeBaseRouterGroup(case.a.app, case.a.client.app).initialize()
    url = '/api/v1/knowledge/bases/kb-test/files/artifact'
    response = await case.a.client.post(url, headers=case.headers, json={'artifact_id': 'art_example'})
    assert response.status_code == 200
    assert (await response.get_json())['data'] == {'task_id': 42}
    for payload in ({}, {'artifact_id': ''}, {'artifact_id': 'art_example', 'storage_key': 'private'}):
        response = await case.a.client.post(url, headers=case.headers, json=payload)
        assert response.status_code == 400
    for error, status in ((PermissionDeniedError('resource.view'), 403), (FileNotFoundError('hidden'), 404)):
        service.store_artifact.side_effect = error
        response = await case.a.client.post(url, headers=case.headers, json={'artifact_id': 'art_example'})
        assert response.status_code == status


async def test_cancelled_ingestion_retains_source_holder_for_reconciliation(artifact_replicas):
    runtime, tasks, ctx = await setup(artifact_replicas)
    artifact = await runtime.ap.artifact_service.create(artifact_replicas.context, 'guide.txt', b'bytes', 'text/plain')
    entered = asyncio.Event()

    async def waiting(*args):
        entered.set()
        await asyncio.Event().wait()

    runtime.ap.plugin_connector.call_rag_ingest.side_effect = waiting
    await runtime.store_artifact(artifact_replicas.context, artifact['id'])
    await asyncio.wait_for(entered.wait(), 5)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    file = (await rows(runtime))[0]
    assert file.status == 'interrupted'
    with pytest.raises(RuntimeError, match='interrupted'):
        await runtime.delete_file(ctx, file.uuid)
    with pytest.raises(Exception, match='in use'):
        await runtime.ap.artifact_service.delete(artifact_replicas.context, artifact['id'])


async def test_upstream_kb_failure_propagates_and_runtime_is_not_discarded(artifact_replicas):
    from langbot.pkg.rag.knowledge.kbmgr import RAGManager

    runtime, _, ctx = await setup(artifact_replicas)
    runtime.ap.plugin_connector.rag_on_kb_delete.side_effect = RuntimeError('upstream delete failed')
    manager = SimpleNamespace(
        _to_execution_context=AsyncMock(return_value=ctx),
        get_knowledge_base_by_uuid=AsyncMock(return_value=runtime),
        _pop_runtime=Mock(),
    )
    with pytest.raises(RuntimeError, match='upstream delete failed'):
        await RAGManager.delete_knowledge_base(manager, ctx, runtime.get_uuid())
    manager._pop_runtime.assert_not_called()
    runtime.ap.plugin_connector.rag_on_kb_delete.side_effect = None
    await RAGManager.delete_knowledge_base(manager, ctx, runtime.get_uuid())
    manager._pop_runtime.assert_called_once()


async def test_engine_rebinding_during_read_does_not_return_bytes(artifact_replicas, monkeypatch):
    case = artifact_replicas
    runtime, tasks, ctx = await setup(case)
    artifact = await runtime.ap.artifact_service.create(case.context, 'guide.txt', b'private', 'text/plain')
    await runtime.store_artifact(case.context, artifact['id'])
    await asyncio.gather(*tasks)
    file = (await rows(runtime))[0]
    original = runtime.ap.artifact_service.read_business

    async def changed(*args, **kwargs):
        result = await original(*args, **kwargs)
        await case.b.app.persistence_mgr.execute_async(
            sa.update(KnowledgeBase)
            .where(KnowledgeBase.uuid == runtime.get_uuid())
            .values(knowledge_engine_plugin_id='replacement/engine')
        )
        return result

    monkeypatch.setattr(runtime.ap.artifact_service, 'read_business', changed)
    with pytest.raises(WorkspaceNotFoundError):
        await RAGRuntimeService(runtime.ap).get_file_stream(ctx, f'artifact:{file.uuid}', plugin_id='test/engine')


async def test_file_detach_during_read_does_not_return_bytes(artifact_replicas, monkeypatch):
    case = artifact_replicas
    runtime, tasks, ctx = await setup(case)
    artifact = await runtime.ap.artifact_service.create(case.context, 'guide.txt', b'private', 'text/plain')
    await runtime.store_artifact(case.context, artifact['id'])
    await asyncio.gather(*tasks)
    file = (await rows(runtime))[0]
    content = runtime.ap.artifact_service.content
    original = content._read

    async def detached(*args, **kwargs):
        value = await original(*args, **kwargs)
        async with case.b.app.persistence_mgr.tenant_uow(ctx.workspace_uuid):
            await case.b.app.artifact_service.release_business(
                ctx,
                artifact['id'],
                holder_type='knowledge_file',
                holder_id=file.uuid,
            )
            await case.b.app.persistence_mgr.execute_async(sa.delete(File).where(File.uuid == file.uuid))
        return value

    monkeypatch.setattr(content, '_read', detached)
    with pytest.raises(FileNotFoundError):
        await RAGRuntimeService(runtime.ap).get_file_stream(ctx, f'artifact:{file.uuid}', plugin_id='test/engine')


async def _interrupt_one_ingestion(case):
    runtime, tasks, ctx = await setup(case)
    artifact = await runtime.ap.artifact_service.create(case.context, 'guide.txt', b'bytes', 'text/plain')
    entered = asyncio.Event()

    async def waiting(*args):
        entered.set()
        await asyncio.Event().wait()

    runtime.ap.plugin_connector.call_rag_ingest.side_effect = waiting
    await runtime.store_artifact(case.context, artifact['id'])
    await asyncio.wait_for(entered.wait(), 5)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert (await rows(runtime))[0].status == 'interrupted'
    return runtime, artifact


async def test_kb_with_only_interrupted_ingestion_can_be_deleted(artifact_replicas):
    """Whole-KB deletion drops the engine collection, settling interrupted outcomes."""
    case = artifact_replicas
    runtime, artifact = await _interrupt_one_ingestion(case)
    runtime.ap.rag_mgr = SimpleNamespace(delete_knowledge_base=AsyncMock())

    await KnowledgeService(runtime.ap)._delete_knowledge_base_records(case.context, runtime.get_uuid())

    runtime.ap.rag_mgr.delete_knowledge_base.assert_awaited_once()
    assert not await rows(runtime)
    remaining = (
        await runtime.ap.persistence_mgr.execute_async(
            sa.select(KnowledgeBase).where(KnowledgeBase.uuid == runtime.get_uuid())
        )
    ).all()
    assert not remaining
    # The knowledge-file holder was released with the file.
    await runtime.ap.artifact_service.delete(case.context, artifact['id'])


async def test_kb_with_active_ingestion_refuses_deletion_as_conflict(artifact_replicas):
    from langbot.pkg.rag.errors import KnowledgeIngestionInProgressError

    case = artifact_replicas
    runtime, tasks, ctx = await setup(case)
    artifact = await runtime.ap.artifact_service.create(case.context, 'guide.txt', b'bytes', 'text/plain')
    entered = asyncio.Event()

    async def waiting(*args):
        entered.set()
        await asyncio.Event().wait()

    runtime.ap.plugin_connector.call_rag_ingest.side_effect = waiting
    await runtime.store_artifact(case.context, artifact['id'])
    await asyncio.wait_for(entered.wait(), 5)
    runtime.ap.rag_mgr = SimpleNamespace(delete_knowledge_base=AsyncMock())
    try:
        with pytest.raises(KnowledgeIngestionInProgressError):
            await KnowledgeService(runtime.ap)._delete_knowledge_base_records(case.context, runtime.get_uuid())
        runtime.ap.rag_mgr.delete_knowledge_base.assert_not_awaited()
        assert len(await rows(runtime)) == 1
        kb = (
            await runtime.ap.persistence_mgr.execute_async(
                sa.select(KnowledgeBase).where(KnowledgeBase.uuid == runtime.get_uuid())
            )
        ).first()
        assert kb is not None and kb.deleting is False
    finally:
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]


async def test_vector_upsert_refused_once_kb_deletion_started(artifact_replicas):
    case = artifact_replicas
    runtime, _, ctx = await setup(case)
    ap = runtime.ap
    ap.vector_db_mgr = SimpleNamespace(upsert=AsyncMock(), search=AsyncMock(return_value=[]))
    service = RAGRuntimeService(ap)
    service._validate_execution_context = AsyncMock()

    await service.vector_upsert(ctx, runtime.get_uuid(), [[0.1]], ['a'])
    assert ap.vector_db_mgr.upsert.await_count == 1

    await ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == runtime.get_uuid()).values(deleting=True)
    )
    with pytest.raises(WorkspaceNotFoundError):
        await service.vector_upsert(ctx, runtime.get_uuid(), [[0.1]], ['b'])
    assert ap.vector_db_mgr.upsert.await_count == 1
    # Reads still resolve so the engine can tear the collection down.
    await service.vector_search(ctx, runtime.get_uuid(), [0.1], 1)


async def test_knowledge_reader_gets_bound_original_but_cannot_read_unrelated_files(artifact_replicas):
    from langbot.pkg.api.authz import Permission, PermissionDeniedError
    from langbot.pkg.api.http.controller.groups.knowledge.base import KnowledgeBaseRouterGroup

    case = artifact_replicas
    kb, tasks, _ = await setup(case)
    other, _, _ = await setup(case)
    ap = case.a.app
    ap.knowledge_service = KnowledgeService(ap)
    await KnowledgeBaseRouterGroup(ap, case.a.client.app).initialize()
    body = '# 时刻表\r\n\r\n**发车** [线路](guide.md)\r\n'.encode()
    artifact = await ap.artifact_service.create(case.context, '星港.md', body, 'text/html')
    await kb.store_artifact(case.context, artifact['id'])
    await asyncio.gather(*tasks)
    file = (await rows(kb))[0]
    viewer = replace(
        case.context,
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=str(uuid.uuid4())),
        workspace=replace(case.context.workspace, permissions=frozenset({Permission.RESOURCE_VIEW.value})),
    )
    with pytest.raises(FileNotFoundError):
        await ap.artifact_service.read(viewer, artifact['id'])
    original = await ap.knowledge_service.read_file_original(viewer, kb.get_uuid(), file.uuid)
    assert original['content'] == body
    with pytest.raises(WorkspaceNotFoundError):
        await ap.knowledge_service.read_file_original(viewer, other.get_uuid(), file.uuid)
    with pytest.raises(PermissionDeniedError):
        await ap.knowledge_service.read_file_original(
            replace(viewer, workspace=replace(viewer.workspace, permissions=frozenset())), kb.get_uuid(), file.uuid
        )
    url = f'/api/v1/knowledge/bases/{kb.get_uuid()}/files/{file.uuid}'
    response = await case.a.client.get(url + '/original', headers=case.headers)
    assert response.status_code == 200 and await response.get_data() == body
    assert response.mimetype == 'text/markdown'
    assert response.headers['Content-Disposition'].startswith('attachment;')
    assert 'no-store' in response.headers['Cache-Control']
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert (await case.a.client.get(url + '/chunks?limit=0', headers=case.headers)).status_code == 400
    await kb.delete_file(ExecutionContext.from_request(case.context), file.uuid)
    assert (await case.a.client.get(url + '/original', headers=case.headers)).status_code == 404


async def test_historical_file_lists_only_its_own_stored_passages(artifact_replicas):
    from langbot.pkg.entity.persistence.rag import Chunk

    case = artifact_replicas
    kb, _, ctx = await setup(case)
    ap = kb.ap
    service = KnowledgeService(ap)
    file_ids = [str(uuid.uuid4()) for _ in range(2)]
    for i, file_id in enumerate(file_ids):
        await ap.persistence_mgr.execute_async(
            sa.insert(File).values(
                uuid=file_id,
                workspace_uuid=ctx.workspace_uuid,
                kb_id=kb.get_uuid(),
                file_name=f'{i}.pdf',
            )
        )
        await ap.persistence_mgr.execute_async(
            sa.insert(Chunk).values(
                uuid=f'chunk-{i}',
                file_id=file_id,
                workspace_uuid=ctx.workspace_uuid,
                text=f'passage {i}',
            )
        )
    assert await service.list_file_chunks(case.context, kb.get_uuid(), file_ids[0]) == {
        'items': [{'id': 'chunk-0', 'document': 'passage 0', 'metadata': {}}],
        'total': 1,
    }
    assert await service.list_file_chunks(case.context, kb.get_uuid(), file_ids[0], limit=1, offset=1) == {
        'items': [],
        'total': 1,
    }
    with pytest.raises(WorkspaceNotFoundError):
        await service.read_file_original(case.context, kb.get_uuid(), file_ids[0])


async def test_rename_changes_only_the_scoped_document_label(artifact_replicas):
    from langbot.pkg.api.http.controller.groups.knowledge.base import KnowledgeBaseRouterGroup
    from langbot.pkg.operation_trace.service import classify

    case = artifact_replicas
    kb, tasks, ctx = await setup(case)
    ap, client = kb.ap, case.a.client
    ap.knowledge_service = KnowledgeService(ap)
    await KnowledgeBaseRouterGroup(ap, client.app).initialize()
    body = '# 乘车时刻表'.encode()
    artifact = await ap.artifact_service.create(case.context, 'guide.md', body, 'text/markdown')
    await kb.store_artifact(case.context, artifact['id'])
    await asyncio.gather(*tasks)
    file = (await rows(kb))[0]
    url = f'/api/v1/knowledge/bases/{kb.get_uuid()}/files/{file.uuid}'

    for invalid in ('', '  ', '../guide.md', 'folder\\guide.md', 'guide\t.md', 'guide.pdf', 'a' * 253 + '.md'):
        assert (await client.patch(url, headers=case.headers, json={'file_name': invalid})).status_code == 400
    viewer = await ap.apikey_service.create_api_key(case.context, 'Reader', scopes=['resource.view'])
    assert (
        await client.patch(url, headers={'X-API-Key': viewer['key']}, json={'file_name': 'copy.md'})
    ).status_code == 403
    assert (
        await client.patch(
            url.replace(kb.get_uuid(), str(uuid.uuid4())), headers=case.headers, json={'file_name': 'copy.md'}
        )
    ).status_code == 404
    foreign = replace(case.context, workspace=replace(case.context.workspace, workspace_uuid=str(uuid.uuid4())))
    with pytest.raises(WorkspaceNotFoundError):
        await ap.knowledge_service.rename_file(foreign, kb.get_uuid(), file.uuid, 'copy.md')

    name = '指南（二）.md'
    change = await client.patch(url, headers=case.headers, json={'file_name': '  ' + name + '  '})
    assert change.status_code == 200, await change.get_data(as_text=True)
    assert (await change.get_json())['data'] == {'display_name': name}
    saved = (await rows(kb))[0]
    assert (saved.uuid, saved.artifact_id, saved.file_name, saved.engine_document_id, saved.display_name) == (
        file.uuid,
        artifact['id'],
        'guide.md',
        file.engine_document_id,
        name,
    )
    ap.plugin_connector.call_rag_ingest.assert_awaited_once()
    original = await client.get(url + '/original', headers=case.headers)
    assert original.status_code == 200 and await original.get_data() == body
    assert 'guide.md' in original.headers['Content-Disposition']

    ap.plugin_connector.call_rag_retrieve = AsyncMock(
        return_value={
            'results': [
                {
                    'id': 'chunk',
                    'metadata': {'file_id': file.uuid, 'document_name': 'guide.md'},
                    'content': [{'type': 'text', 'text': 'passage', 'file_name': 'guide.md'}],
                    'distance': 0,
                },
            ]
        }
    )
    (hit,) = await kb.retrieve(ctx, 'passage')
    assert hit.metadata == {'file_id': file.uuid, 'document_name': name}
    assert hit.content[0].file_name == name and hit.content[0].text == 'passage'
    trace = classify('PATCH', '/api/v1/knowledge/bases/<knowledge_base_uuid>/files/<file_id>')
    assert (trace.action, trace.bucket, trace.resource_type) == ('update', 'write', 'file')

    await kb.delete_file(ctx, file.uuid)
    assert (await client.patch(url, headers=case.headers, json={'file_name': 'deleted.md'})).status_code == 404


async def test_saved_knowledge_references_cover_selected_runners_and_workflow_nodes(artifact_replicas):
    runtime, _, ctx = await setup(artifact_replicas)
    kb = runtime.get_uuid()
    ap = runtime.ap
    runner_id = 'plugin:example/custom/default'
    descriptor = SimpleNamespace(
        id=runner_id,
        supports_knowledge_retrieval=lambda: True,
        permissions=SimpleNamespace(knowledge_bases=['retrieve']),
        config_schema=[{'name': 'manuals', 'type': 'select-knowledge-bases', 'default': [kb]}],
    )
    ap.runner_registry = SimpleNamespace(list_runners=AsyncMock(return_value=[descriptor]))
    service = KnowledgeService(ap)

    def runner(values, selected=runner_id):
        return {'runner': {'id': selected}, 'runner_config': {selected: values}}

    # Cross an internal SQL batch even when nearly all selected resources do not match.
    for index in range(18):
        config = runner({} if index == 17 else {'manuals': [], 'prompt': kb})
        await ap.persistence_mgr.execute_async(
            sa.insert(LegacyPipeline).values(
                workspace_uuid=ctx.workspace_uuid,
                uuid=f'pipeline-{index:02}',
                name='Chat',
                description='',
                stages=[],
                for_version='4',
                config={'ai': config},
            )
        )
    await ap.persistence_mgr.execute_async(
        sa.insert(Agent).values(
            workspace_uuid=ctx.workspace_uuid,
            uuid='agent',
            name='Agent',
            kind='agent',
            config=runner({'manuals': [], 'knowledge-bases': [kb]}),
        )
    )
    graph = {
        'nodes': [
            {'id': 'literal', 'type': 'knowledge', 'config': {'kb_uuid': kb}},
            {'id': 'inline', 'type': 'agent', 'config': {'agent': runner({'manuals': [kb]})}},
            {'id': 'dynamic', 'type': 'agent', 'config': {'agent': runner({'manuals': ['{{ memory.secret }}']})}},
            {
                'id': 'prompt',
                'type': 'agent',
                'config': {'agent': runner({'manuals': [], 'prompt': '{{ memory.secret }}'})},
            },
            {
                'id': 'missing-runner',
                'type': 'agent',
                'config': {'agent': runner({}, 'plugin:example/missing/default')},
            },
        ]
    }
    await ap.persistence_mgr.execute_async(
        sa.insert(Workflow).values(
            workspace_uuid=ctx.workspace_uuid,
            uuid='flow',
            name='Flow',
            graph=graph,
            is_enabled=False,
        )
    )
    await ap.persistence_mgr.execute_async(
        sa.insert(Bot).values(
            workspace_uuid=ctx.workspace_uuid,
            uuid='bot',
            name='Bot',
            description='',
            adapter='test',
            adapter_config={},
            enable=True,
            event_bindings=[{'id': 'route', 'enabled': False, 'target_type': 'workflow', 'target_uuid': 'flow'}],
        )
    )
    page = await service.list_knowledge_base_references(ctx, kb, limit=3)
    assert page['total'] == 7 and page['next_offset'] == 3
    assert [(r['kind'], r['uuid']) for r in page['rows']] == [
        ('pipeline', 'pipeline-17'),
        ('agent', 'agent'),
        ('workflow', 'flow'),
    ]
    assert page['rows'][2]['node_id'] == 'literal'
    ap.runner_registry.list_runners.assert_awaited_once_with(ctx, bound_plugins=None, usage=None)
    rest = await service.list_knowledge_base_references(ctx, kb, offset=3)
    assert 'next_offset' not in rest and 'memory.secret' not in str(rest)
    inline, dynamic, missing, route = rest['rows']
    assert (inline['node_id'], inline['runner_id'], inline['relation'], inline['enabled']) == (
        'inline',
        runner_id,
        'direct',
        False,
    )
    assert (dynamic['node_id'], dynamic['reason']) == ('dynamic', 'dynamic_target')
    assert (missing['node_id'], missing['reason']) == ('missing-runner', 'runner_unavailable')
    assert (route['kind'], route['target_uuid'], route['enabled'], route['route_enabled']) == (
        'bot',
        'flow',
        True,
        False,
    )
    with pytest.raises(WorkspaceNotFoundError):
        await service.list_knowledge_base_references(replace(ctx, workspace_uuid=str(uuid.uuid4())), kb)
