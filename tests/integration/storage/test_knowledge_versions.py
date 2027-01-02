"""Exercise scoped revision history and atomic publication through the normal HTTP and application APIs."""

import asyncio
import base64
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from PIL import Image
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.api.application import ApplicationAPIException
from langbot.pkg.api.authz import Permission
from langbot.pkg.agent.runner.knowledge_lookup import select_figure
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.rag.knowledge import document_images, vision
from langbot.pkg.api.http.controller.groups.knowledge.base import KnowledgeBaseRouterGroup
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.api.http.service.knowledge_documents import DocumentConflict, DocumentIndexError
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase, KnowledgeFileVersion
from langbot.pkg.rag.knowledge.kbmgr import RAGManager
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from tests.integration.storage.artifact_helpers import artifact_replicas, persistence_case, replicas  # noqa: F401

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
        parse_original_markdown=AsyncMock(return_value=('# Original\n', set())),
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


@pytest.mark.parametrize('mode', ['full_text', 'legacy'])
async def test_delete_failed_langrag_upload_without_plugin(documents, mode):
    d = documents
    await d.ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == d.kb_id).values(retrieval_mode=mode)
    )
    file_id = str(uuid4())
    await d.ap.persistence_mgr.execute_async(
        sa.insert(File).values(
            workspace_uuid=d.context.workspace_uuid,
            kb_id=d.kb_id,
            uuid=file_id,
            file_name='v1/instance/workspace/1/upload_document/upload/notes.md',
            status='failed',
        )
    )
    d.ap.rag_mgr = RAGManager(d.ap)
    await d.ap.rag_mgr.initialize()
    d.ap.rag_runtime_service = RAGRuntimeService(d.ap)
    d.ap.vector_db_mgr = SimpleNamespace(delete_by_file_id=AsyncMock())
    response = await d.client.delete(f'{d.url}/files/{file_id}', headers=d.headers)
    assert response.status_code == 200, await response.get_json()
    assert (await response.get_json())['code'] == 0
    listing = await d.client.get(f'{d.url}/files', headers=d.headers)
    assert (await listing.get_json())['data']['files'] == []
    if mode == 'legacy':
        d.ap.vector_db_mgr.delete_by_file_id.assert_awaited_once_with(
            execution_context=ExecutionContext.from_request(d.context), knowledge_base_uuid=d.kb_id, file_ids=[file_id]
        )
    else:
        d.ap.vector_db_mgr.delete_by_file_id.assert_not_awaited()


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
    fourth = await d.client.put(path + '/document', headers=d.headers, json={'expected_version': 3, 'markdown': 'four'})
    assert (await fourth.get_json())['data']['version'] == 4
    missing = await d.client.get(path + '/versions/1', headers=d.headers)
    assert missing.status_code == 404 and (await missing.get_json())['code'] == 'resource_not_found'
    for expected, status in [(3, 409), (4, 404)]:
        rejected = await d.client.post(
            path + '/versions/1/restore', headers=d.headers, json={'expected_version': expected}
        )
        assert rejected.status_code == status
    # Restoring the oldest retained version must copy it before evicting it.
    restored = await d.client.post(path + '/versions/2/restore', headers=d.headers, json={'expected_version': 4})
    result = (await restored.get_json())['data']
    assert result['version'] == 5 and result['markdown'] == '# New\n'
    versions = await d.client.get(path + '/versions', headers=d.headers)
    assert [v['version'] for v in (await versions.get_json())['data']['versions']] == [5, 4, 3]
    assert (await d.client.get(path + '/versions/2', headers=d.headers)).status_code == 404
    await d.ap.persistence_mgr.execute_async(sa.delete(KnowledgeBase).where(KnowledgeBase.uuid == d.kb_id))
    assert not (
        await d.ap.persistence_mgr.execute_async(
            sa.select(KnowledgeFileVersion.version).where(KnowledgeFileVersion.file_id == file_id)
        )
    ).all()


@pytest.mark.parametrize('restore', [False, True])
async def test_legacy_history_pruned_only_on_successful_publication(documents, restore):
    d = documents
    db = d.ap.persistence_mgr
    doc = await d.ap.knowledge_service.create_document(d.context, d.kb_id, 'legacy', 'one')
    file_id = doc['file_id']
    path = d.url + '/files/' + file_id
    # Seed the shape actually left by earlier releases, bypassing the new write limit.
    async with db.tenant_uow(d.context.workspace_uuid) as uow:
        for number in range(2, 6):
            await uow.execute(
                sa.insert(KnowledgeFileVersion).values(
                    workspace_uuid=d.context.workspace_uuid, file_id=file_id, version=number, markdown=str(number)
                )
            )
        await uow.execute(sa.update(File).where(File.uuid == file_id).values(document_version=5))

    async def check_history(expected):
        response = await d.client.get(path + '/versions', headers=d.headers)
        assert [v['version'] for v in (await response.get_json())['data']['versions']] == expected
        stored = await db.execute_async(
            sa.select(KnowledgeFileVersion.version)
            .where(KnowledgeFileVersion.file_id == file_id)
            .order_by(KnowledgeFileVersion.version.desc())
        )
        assert list(stored.scalars()) == expected
        current = await d.client.get(path + '/document', headers=d.headers)
        assert (await current.get_json())['data']['version'] == expected[0]

    async def write():
        if restore:
            return await d.client.post(path + '/versions/1/restore', headers=d.headers, json={'expected_version': 5})
        return await d.client.put(
            path + '/document', headers=d.headers, json={'expected_version': 5, 'markdown': 'six'}
        )

    await check_history([5, 4, 3, 2, 1])
    d.runtime.publish_markdown_index.side_effect = RuntimeError('fail publication')
    failed = await write()
    assert failed.status_code == 502 and (await failed.get_json())['code'] == 'knowledge_document_index_failed'
    await check_history([5, 4, 3, 2, 1])
    d.runtime.publish_markdown_index.side_effect = None
    result = (await (await write()).get_json())['data']
    assert result['version'] == 6 and result['markdown'] == ('one' if restore else 'six')
    retry = await write()
    assert retry.status_code == 409 and (await retry.get_json())['code'] == 'knowledge_document_conflict'
    await check_history([6, 5, 4])


def _png(color='blue'):
    data = io.BytesIO()
    Image.new('RGB', (2000, 250), color).save(data, 'PNG')
    return data.getvalue()


async def test_images_require_a_bound_file_or_the_temporary_owner_and_follow_history(documents):
    d = documents
    service = d.ap.knowledge_service
    viewer = replace(
        d.context,
        principal=replace(d.context.principal, account_uuid=str(uuid4())),
        workspace=replace(d.context.workspace, permissions=frozenset({Permission.RESOURCE_VIEW.value})),
    )
    content = _png()
    upload = await d.client.post(d.url + '/images', data=content, headers=d.headers)
    assert upload.status_code == 200, await upload.get_data(as_text=True)
    image_id = (await upload.get_json())['data']['id']
    with pytest.raises(FileNotFoundError):
        await service.read_document_image(viewer, d.kb_id, image_id)
    with pytest.raises(ApplicationAPIException) as denied:
        await d.ap.application_api.execute('knowledge.image.create', viewer, {'kb_uuid': d.kb_id, 'content': content})
    assert denied.value.error.status_code == 403
    uri = f'![board](kb-image:{image_id})'
    doc = await service.create_document(d.context, d.kb_id, 'port', uri)
    other = await service.create_document(d.context, d.kb_id, 'unrelated', 'nothing')
    assert (await service.read_document_image(viewer, d.kb_id, image_id, doc['file_id']))['content'] == content
    with pytest.raises(FileNotFoundError):
        await service.read_document_image(viewer, d.kb_id, image_id, other['file_id'])
    path = d.url + '/images/' + image_id + '?file_id=' + doc['file_id']
    response = await d.client.get(path, headers=d.headers)
    assert response.mimetype == 'image/png' and await response.get_data() == content
    assert 'no-store' in response.headers['Cache-Control']
    await service.save_document(d.context, d.kb_id, doc['file_id'], 1, 'updated')
    assert (await d.client.get(path, headers=d.headers)).status_code == 200
    restored = await service.restore_document_version(d.context, d.kb_id, doc['file_id'], 1, 2)
    assert restored['markdown'] == uri
    d.ap.rag_mgr.delete_knowledge_base = AsyncMock()
    await service._delete_knowledge_base_records(d.context, d.kb_id)
    assert (await d.ap.artifact_service.get(d.context, image_id))['lifecycle'] == 'temporary'


async def test_saved_inline_images_are_deduplicated_and_invalid_images_do_not_publish(documents):
    d = documents
    service = d.ap.knowledge_service
    sample = '![port](data:image/png;base64,' + base64.b64encode(_png()).decode() + ')'
    doc = await service.create_document(d.context, d.kb_id, 'guide', sample + '\n' + sample)
    left, right = doc['markdown'].splitlines()
    assert left == right and left.startswith('![port](kb-image:art_')
    assert 'base64' not in str(d.runtime.stage_markdown_index.await_args)
    with pytest.raises(document_images.InvalidImage):
        await service.save_document(d.context, d.kb_id, doc['file_id'], 1, '![x](data:image/png;base64,YWJj)')
    assert await service.read_document(d.context, d.kb_id, doc['file_id']) == doc
    d.runtime.stage_markdown_index.assert_awaited_once()
    too_many = '\n'.join(f'![{i}](kb-image:art_{i:032x})' for i in range(33))
    with pytest.raises(document_images.ImageBudget):
        await service.create_document(d.context, d.kb_id, 'too many', too_many)


@pytest.mark.parametrize('with_chunk_ids', [True, False])
async def test_figure_reference_survives_counting_but_not_loss_of_its_source(documents, monkeypatch, with_chunk_ids):
    d = documents
    image = base64.b64encode(_png()).decode()
    doc = await d.ap.knowledge_service.create_document(
        d.context, d.kb_id, 'routes.md', f'North stop\n![board](data:image/png;base64,{image})\n\nSouth stop'
    )
    query = SimpleNamespace()
    registry = SimpleNamespace(is_resource_allowed=lambda *args: True)
    session = {'run_id': 'run'}
    messages = []
    for text in ('North stop', 'South stop'):
        hit = {'metadata': {'file_id': doc['file_id']}, 'content': [{'text': text}]}
        if with_chunk_ids:
            hit['id'] = text
        vision.remember_hits(query, d.kb_id, [hit])
        messages.append(Message(role='tool', content=json.dumps([hit]), tool_call_id=text))

    async def resolve(*, publish=True):
        return await vision.with_knowledge_images(
            d.ap,
            ExecutionContext.from_request(d.context),
            query,
            messages,
            session,
            registry,
            can_read=True,
            publish=publish,
        )

    counted = await resolve(publish=False)
    assert not session.get('figure_offers')
    assert await resolve() == counted
    (ref,) = session['figure_offers']
    assert session['figure_offers'][ref].source.text == 'North stop'
    receipt = select_figure(session, registry, ref)
    messages.append(Message(role='tool', content=json.dumps(receipt), tool_call_id='read'))
    assert (await resolve())[-1].content[-1].image_base64

    # The other passage can still offer the same artifact, but needs a new selection.
    messages.pop(0)
    read = AsyncMock(wraps=d.ap.artifact_service.read_business)
    monkeypatch.setattr(d.ap.artifact_service, 'read_business', read)
    counted = await resolve(publish=False)
    assert await resolve() == counted
    read.assert_not_awaited()
    assert not session['selected_figures']
    assert 'error' in select_figure(session, registry, ref)
    (fresh,) = session['figure_offers']
    assert fresh != ref and fresh in counted[-1].content[0].text


async def test_figure_reads_survive_competing_search_results_and_reranking(documents):
    d = documents
    service = d.ap.knowledge_service
    board = '![board](data:image/png;base64,' + base64.b64encode(_png()).decode() + ')'
    south = '![South](data:image/png;base64,' + base64.b64encode(_png('red')).decode() + ')'
    routes = await service.create_document(d.context, d.kb_id, 'routes', f'North stop\n{board}\nSouth stop\n{south}')
    query = SimpleNamespace()
    registry = SimpleNamespace(is_resource_allowed=lambda *args: True)
    session = {'run_id': 'run'}
    messages = []

    def hit(doc, text):
        return {'metadata': {'file_id': doc['file_id']}, 'content': [{'text': text}]}

    def search(results):
        vision.remember_hits(query, d.kb_id, results)
        messages.append(Message(role='tool', content=json.dumps(results), tool_call_id=f'search-{len(messages)}'))

    async def resolve(*, publish=True):
        return await vision.with_knowledge_images(
            d.ap,
            ExecutionContext.from_request(d.context),
            query,
            messages,
            session,
            registry,
            can_read=True,
            publish=publish,
        )

    stops = []
    for i in range(9):
        name = f'Station {i}'
        doc = await service.create_document(d.context, d.kb_id, name, f'{name}\n{board if i == 0 else south}')
        stops.append(hit(doc, name))
    search([hit(routes, 'North stop'), stops[0]])
    await resolve()
    north, station, _ = session['figure_offers']
    for ref in (north, station):
        receipt = select_figure(session, registry, ref)
        messages.append(Message(role='tool', content=json.dumps(receipt), tool_call_id=ref))

    # The same tool batch fills the prompt and document budgets. The new matching
    # caption also ranks the red image above the already selected north board.
    for count in (3, 8):
        search([*stops[1 : count + 1], hit(routes, 'South stop')])
        counted = await resolve(publish=False)
        assert await resolve() == counted
        assert session['selected_figures'] == {north, station}
        assert len(session['figure_offers']) == vision.MAX_FIGURES
        images = [part.image_base64 for part in counted[-1].content if part.image_base64]
        assert len(images) == 2
        for data in images:
            with Image.open(io.BytesIO(base64.b64decode(data.split(',', 1)[1]))) as image:
                assert image.getpixel((0, 0))[2] > 200

    # A new version must invalidate the old selection even if it reuses the same artifact.
    await service.save_document(d.context, d.kb_id, routes['file_id'], 1, routes['markdown'] + '\nUpdated')
    assert sum(bool(part.image_base64) for part in (await resolve())[-1].content) == 1
    assert session['selected_figures'] == {station}


@pytest.mark.parametrize('dropped', ['passage', 'receipt'])
async def test_model_images_are_scoped_to_the_selected_passage_and_not_written_back_to_history(documents, dropped):
    d = documents
    content = _png()
    doc = await d.ap.knowledge_service.create_document(
        d.context,
        d.kb_id,
        'boarding.md',
        'Route 39\n\n![board](data:image/png;base64,' + base64.b64encode(content).decode() + ')',
    )
    query = SimpleNamespace()
    entry = {'content': [{'type': 'text', 'text': 'Route 39'}], 'metadata': {'file_id': doc['file_id']}}
    vision.remember_hits(query, d.kb_id, [entry])
    registry = SimpleNamespace(is_resource_allowed=lambda *args: True)
    session = {'run_id': 'run'}
    can_read = True
    messages = [Message(role='tool', content=json.dumps([entry]), tool_call_id='lookup')]

    async def resolved():
        return await vision.with_knowledge_images(
            d.ap, ExecutionContext.from_request(d.context), query, messages, session, registry, can_read=can_read
        )

    result = await resolved()
    assert len(messages) == 1 and len(result) == 2 and result[-1].role == 'user'
    assert not any(part.image_base64 for part in result[-1].content)
    (ref,) = session['figure_offers']
    assert ref in result[-1].content[0].text
    assert 'error' in select_figure({}, registry, ref)
    before = dict(session['figure_offers'])
    await vision.with_knowledge_images(
        d.ap,
        ExecutionContext.from_request(d.context),
        query,
        messages,
        session,
        registry,
        can_read=True,
        publish=False,
    )
    assert session['figure_offers'] == before
    receipt = select_figure(session, registry, ref)
    messages.append(Message(role='tool', content=json.dumps(receipt), tool_call_id='figure'))
    # LocalAgent summarizes in the same run without the knowledge tool. Its prompt
    # can omit the passage or quote it, but neither request owns the figure selection.
    for prompt in ('Summarize older messages', 'langbot_retrieved_context Route 39'):
        summary = [Message(role='system', content='Summarize'), Message(role='user', content=prompt)]
        auxiliary = await vision.with_knowledge_images(
            d.ap, ExecutionContext.from_request(d.context), query, summary, session, registry, can_read=False
        )
        assert not any(part.image_base64 for msg in auxiliary if isinstance(msg.content, list) for part in msg.content)
        assert session['figure_offers'] == before
        assert session['selected_figures'] == {ref}
    data = (await resolved())[-1].content[-1].image_base64
    assert data.startswith('data:image/jpeg;base64,')
    preview = base64.b64decode(data.split(',', 1)[1])
    with Image.open(io.BytesIO(preview)) as image:
        assert max(image.size) <= vision.MAX_EDGE and image.getpixel((0, 0))[2] > 200
    assert 'base64' not in str(entry) and 'base64' not in messages[0].content
    if dropped == 'passage':
        messages.pop(0)
        assert await resolved() is messages
        assert not session['figure_offers'] and not session['selected_figures']
        assert 'error' in select_figure(session, registry, ref)
        return
    # If compaction drops the receipt, the same passage must no longer inject media.
    messages.pop()
    assert not any(part.image_base64 for part in (await resolved())[-1].content)
    assert not session['selected_figures']
    registry.is_resource_allowed = lambda *args: False
    assert 'error' in select_figure(session, registry, ref)
    assert await resolved() is messages
    registry.is_resource_allowed = lambda *args: True
    can_read = False
    assert 'unavailable' in (await resolved())[-1].content[-1].text
    can_read = True
    messages[0] = Message(role='user', content='Route 39')
    assert await resolved() is messages
    messages[0] = Message(role='user', content='langbot_retrieved_context Route 39')
    assert not (await resolved())[0].content[-1].image_base64
    await d.ap.knowledge_service.save_document(d.context, d.kb_id, doc['file_id'], 1, 'Route 39 only')
    assert await resolved() is messages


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
    d.runtime.publish_markdown_index.side_effect = None
    await service.save_document(*key, 1, 'second')
    await service.save_document(*key, 2, 'third')
    d.runtime.discard_markdown_index.reset_mock()

    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def stage(*_):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
        await release.wait()
        return str(uuid4())

    d.runtime.stage_markdown_index.side_effect = stage
    writers = [asyncio.create_task(service.save_document(*key, 3, text)) for text in ('A', 'B')]
    await asyncio.wait_for(entered.wait(), 5)
    release.set()
    results = await asyncio.gather(*writers, return_exceptions=True)
    assert sum(isinstance(result, DocumentConflict) for result in results) == 1
    winner = next(result for result in results if isinstance(result, dict))
    assert await service.read_document(*key) == winner
    d.runtime.publish_markdown_index.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await service.save_document(*key, 4, 'cancel')
    assert await service.read_document(*key) == winner
    assert [v['version'] for v in (await service.list_document_versions(*key))['versions']] == [4, 3, 2]
    assert d.runtime.discard_markdown_index.await_count == 3  # winner's old index, loser, cancellation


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


async def test_exact_edit_preserves_unseen_text_and_rejects_ambiguous_matches(documents):
    d = documents
    execute = d.ap.application_api.execute
    text = 'aaa\n# Original\n' + '正文' * 10000 + '\nEnd'
    created = await execute(
        'knowledge.document.create', d.context, {'kb_uuid': d.kb_id, 'name': 'Guide', 'markdown': text}
    )
    ids = {'kb_uuid': d.kb_id, 'file_id': created['file_id']}
    edit = {**ids, 'expected_version': 1, 'old_text': 'Original', 'new_text': 'Revised'}
    for old, status in [('aa', 409), ('missing', 409), ('  ', 400)]:
        with pytest.raises(ApplicationAPIException) as rejected:
            await execute('knowledge.document.edit', d.context, {**edit, 'old_text': old})
        assert rejected.value.error.status_code == status
    d.runtime.stage_markdown_index.assert_awaited_once()
    edited = await execute('knowledge.document.edit', d.context, edit)
    assert edited['version'] == 2 and 'markdown' not in edited
    previous = await execute('knowledge.document.version', d.context, {**ids, 'version': 1, 'offset': 16000})
    assert previous['markdown'] == text[16000:] and previous['next_offset'] is None
    with pytest.raises(ApplicationAPIException) as stale:
        await execute('knowledge.document.edit', d.context, edit)
    assert stale.value.error.status_code == 409
    assert (await execute('knowledge.document.get', d.context, ids))['markdown'] == text.replace('Original', 'Revised')
    assert (await execute('knowledge.document.version', d.context, {**ids, 'version': 1}))['markdown'] == text


async def test_chat_agent_can_edit_only_the_frozen_and_still_granted_base(documents):
    from langbot.pkg.agent.runner.knowledge_tools import TOOL_NAME, document_tool
    from langbot.pkg.agent.runner.session_registry import get_session_registry
    from langbot.pkg.agent.runner.resource_policy import ResourcePolicyProjector
    from langbot.pkg.api.http.service.agent import AgentService
    from langbot.pkg.provider.tools.toolmgr import ToolManager

    d = documents
    execution = ExecutionContext.from_request(d.context)
    runner_id = 'plugin:test/runner/default'
    selected = {'knowledge-bases': [d.kb_id, 'read-only']}
    config = {
        'runner': {'id': runner_id},
        'runner_config': {runner_id: selected},
        'editable_knowledge_base_uuids': [d.kb_id],
    }
    await d.ap.persistence_mgr.execute_async(
        sa.update(KnowledgeBase).where(KnowledgeBase.uuid == d.kb_id).values(initialized=True)
    )
    d.ap.agent_service = AgentService(d.ap)
    d.ap.runner_registry = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(usages=['agent'], config_schema=[]))
    )
    d.ap.llm_model_service = SimpleNamespace(apply_default_model=AsyncMock(return_value=selected))
    d.ap.rag_mgr.get_knowledge_base_details = AsyncMock(return_value={'uuid': d.kb_id})
    d.runtime.reconcile_interrupted_ingestions = AsyncMock()
    for invalid in ['unbound', 'read-only']:
        with pytest.raises(ValueError):
            await d.ap.agent_service.create_agent(
                d.context, {'config': {**config, 'editable_knowledge_base_uuids': [invalid]}}
            )
    agent = await d.ap.agent_service.create_agent(d.context, {'config': config})
    policy = ResourcePolicyProjector.from_agent_config(config, selected, allowed_platform_tool_names=[])
    binding = SimpleNamespace(processor_type='agent', resource_policy=policy)
    event = SimpleNamespace(event_type='message.received', source='platform')
    bases = [{'kb_id': kb, 'operations': ['list', 'retrieve']} for kb in selected['knowledge-bases']]
    tool = document_tool(binding, event, bases, ['call', 'detail'])
    registry, run = get_session_registry(), str(uuid4())
    await registry.register(
        run,
        runner_id,
        None,
        'test/runner',
        {'tools': [tool], 'knowledge_bases': bases},
        workspace_id=execution.workspace_uuid,
        processor_type='agent',
        processor_id=agent['uuid'],
        editable_knowledge_base_uuids=policy.editable_knowledge_base_uuids,
    )
    session = await registry.get(run)
    query = SimpleNamespace(_execution_context=execution, _agent_run_session=session, variables={})
    manager = ToolManager(d.ap)
    d.ap.monitoring_service = SimpleNamespace(record_tool_call=AsyncMock())

    async def call(action, kb_uuid=d.kb_id, **args):
        return await manager.execute_func_call(
            TOOL_NAME,
            {'action': action, 'kb_uuid': kb_uuid, **args},
            query,
            {'source': 'knowledge', 'source_id': TOOL_NAME},
        )

    try:
        created = await call('create', name='Guide', markdown='# Hello\n' + 'a' * 8100)
        file_id = created['file_id']
        files = await call('files')
        assert files['files'][0]['file_id'] == file_id and files['next_offset'] is None
        page = await call('read', file_id=file_id)
        assert page['version'] == 1 and page['next_offset'] == 8000
        assert (await call('read', file_id=file_id, offset=8000))['markdown'] == 'a' * 108
        result = await call('edit', file_id=file_id, expected_version=1, old_text='Hello', new_text='Welcome')
        assert result['version'] == 2 and (await call('read', file_id=file_id))['markdown'].startswith('# Welcome')
        with pytest.raises(ValueError):
            await call('delete', file_id=file_id)
        # A second bound base was never included in this run's edit grant.
        with pytest.raises(PermissionError):
            await call('create', kb_uuid='read-only', name='Other', markdown='No')
        await d.ap.agent_service.update_agent(
            d.context, agent['uuid'], {'config': {**config, 'editable_knowledge_base_uuids': []}}
        )
        with pytest.raises(PermissionError):
            await call('edit', file_id=file_id, expected_version=2, old_text='Welcome', new_text='Changed')
        assert d.runtime.stage_markdown_index.await_count == 2
        recorded = d.ap.monitoring_service.record_tool_call.await_args_list
        assert recorded
        for entry in recorded:
            assert not {'markdown', 'old_text', 'new_text', 'name'}.intersection(entry.kwargs['arguments'])
            assert not {'markdown', 'files'}.intersection(entry.kwargs['result'] or {})
    finally:
        await registry.unregister(run)
    with pytest.raises(PermissionError):
        await call('read', file_id=file_id)
