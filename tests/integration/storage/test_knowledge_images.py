"""Image selection through current retrieval payloads and document-scoped artifact bindings."""

import base64
import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.provider.modelmgr.request_budget import RequestBudget
from langbot.pkg.entity.persistence.artifact import ArtifactReference
from langbot.pkg.entity.persistence.rag import KnowledgeBase
from langbot.pkg.rag.knowledge import document_images, vision
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from langbot.pkg.storage import artifact_references, artifacts
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.integration.storage.test_knowledge_artifacts import rows, setup
from tests.integration.storage.test_knowledge_versions import (  # noqa: F401
    artifact_replicas,
    documents,
    persistence_case,
    replicas,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _pdf(sections):
    """Each page draws one label and optionally one solid-colour embedded figure."""
    pdf = PdfWriter()
    for text, color in sections:
        page = pdf.add_blank_page(360, 480)
        font = DictionaryObject(
            {
                NameObject('/Type'): NameObject('/Font'),
                NameObject('/Subtype'): NameObject('/Type1'),
                NameObject('/BaseFont'): NameObject('/Helvetica'),
            }
        )
        resources = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F'): font})})
        commands = f'BT /F 10 Tf 20 420 Td ({text}) Tj ET'
        if color:
            pic = DecodedStreamObject()
            pic.update(
                {
                    NameObject('/Type'): NameObject('/XObject'),
                    NameObject('/Subtype'): NameObject('/Image'),
                    NameObject('/Width'): NumberObject(10),
                    NameObject('/Height'): NumberObject(10),
                    NameObject('/BitsPerComponent'): NumberObject(8),
                    NameObject('/ColorSpace'): NameObject('/DeviceRGB'),
                }
            )
            pic.set_data(bytes(color) * 100)
            resources[NameObject('/XObject')] = DictionaryObject({NameObject('/Pic'): pdf._add_object(pic)})
            commands += ' q 100 0 0 100 12 12 cm /Pic Do Q'
        page[NameObject('/Resources')] = resources
        stream = DecodedStreamObject()
        stream.set_data(commands.encode())
        page[NameObject('/Contents')] = pdf._add_object(stream)
    buf = io.BytesIO()
    pdf.write(buf)
    return buf.getvalue()


def _images(parts):
    return [
        Image.open(io.BytesIO(base64.b64decode(part.image_base64.split(',', 1)[1]))).getpixel((0, 0))
        for part in parts
        if part.type == 'image_base64'
    ]


async def _resolve(d, query, payload, input_budget=None):
    messages = [Message(role='tool', content=json.dumps(payload), tool_call_id='lookup')]
    resolved = await vision.with_knowledge_images(
        d.ap,
        ExecutionContext.from_request(d.context),
        query,
        SimpleNamespace(model_entity=SimpleNamespace(abilities=['vision'])),
        messages,
        {'run_id': 'run'},
        SimpleNamespace(is_resource_allowed=lambda *args: True),
        input_budget=input_budget,
    )
    assert messages[0].content == json.dumps(payload)
    return resolved[-1].content


@pytest.mark.parametrize('extension', ['md', 'pdf'])
async def test_missing_markdown_receipt_never_drops_the_only_source(documents, artifact_replicas, extension):  # noqa: F811
    d = documents
    runtime, tasks, _ = await setup(artifact_replicas, kb_id=d.kb_id)
    runtime.knowledge_base_entity.knowledge_engine_plugin_id = LANGRAG_PLUGIN_ID
    runtime.knowledge_base_entity.retrieval_mode = 'full_text'
    d.ap.rag_runtime_service = RAGRuntimeService(d.ap)
    d.ap.plugin_connector.call_rag_ingest.side_effect = lambda _, request: {
        'status': 'completed',
        'document_id': request['file_object']['metadata']['document_id'],
    }
    source = '# Flight\n\n**Boarding** at gate 12'
    body = source.encode('utf-8-sig') if extension == 'md' else _pdf([('Boarding', None)])
    mime = 'text/markdown' if extension == 'md' else 'application/pdf'
    artifact = await d.ap.artifact_service.create(d.context, f'flight.{extension}', body, mime)
    await runtime.store_artifact(d.context, artifact['id'])
    if extension == 'md':
        await tasks[0]
        file = (await rows(runtime))[0]
        assert file.status == 'completed' and file.artifact_id is None
        doc = await d.ap.knowledge_service.read_document(d.context, d.kb_id, file.uuid)
        assert doc['markdown'] == source
    else:
        with pytest.raises(ValueError, match='Update LangRAG'):
            await tasks[0]
        file = (await rows(runtime))[0]
        assert file.status == 'interrupted' and file.artifact_id == artifact['id']
        assert not file.document_version


@pytest.mark.parametrize('retain', [False, True])
async def test_pdf_uses_only_figures_from_matching_page(documents, artifact_replicas, retain):  # noqa: F811
    d = documents
    red, blue = (255, 0, 0), (0, 0, 255)
    # No colour names in the searchable text. The second label is adjacent to the previous page's image.
    raw = _pdf([('Terminal North', red), ('Terminal South', blue), ('Terminal West', red)])
    runtime, tasks, _ = await setup(artifact_replicas, kb_id=d.kb_id)
    runtime.knowledge_base_entity.knowledge_engine_plugin_id = LANGRAG_PLUGIN_ID
    runtime.knowledge_base_entity.retrieval_mode = 'full_text'
    d.ap.rag_runtime_service = RAGRuntimeService(d.ap)
    ingest = d.ap.plugin_connector.call_rag_ingest
    ingest.side_effect = lambda _, request: {
        'status': 'completed',
        'document_id': request['file_object']['metadata']['document_id'],
    }
    pdf = await d.ap.artifact_service.create(d.context, 'flight.pdf', raw, 'application/pdf')
    if retain:
        await d.ap.persistence_mgr.execute_async(
            sa.update(KnowledgeBase).where(KnowledgeBase.uuid == d.kb_id).values(retain_originals=True)
        )
    await runtime.store_artifact(d.context, pdf['id'])
    await tasks[0]
    file = (await rows(runtime))[0]
    doc = await d.ap.knowledge_service.read_document(d.context, d.kb_id, file.uuid)
    md = doc['markdown']
    assert len(set(document_images._REFERENCE.findall(md))) == 2 and md.count('![](kb-image:') == 3
    assert 'base64' not in md
    parsed = ingest.await_args.args[1]['parsed_content']
    assert parsed['text'] == md
    assert [section['page'] for section in parsed['sections']] == [1, 2, 3]
    assert 'Terminal North' not in parsed['sections'][1]['content']
    assert 'Terminal South' in parsed['sections'][1]['content']
    if retain:
        original = await d.ap.knowledge_service.read_file_original(d.context, d.kb_id, file.uuid)
        assert original['content'] == raw
    else:
        assert file.artifact_id is None
        assert (await d.ap.artifact_service.read(d.context, pdf['id']))['content'] == raw
        assert (await d.client.get(d.url + f'/files/{file.uuid}/original', headers=d.headers)).status_code == 404
    query = SimpleNamespace()
    page = {'document_id': doc['file_id'], 'items': [{'chunk_id': '2', 'text': 'Terminal South'}]}
    vision.remember_page(query, d.kb_id, page)
    parts = await _resolve(d, query, page)
    pixels = _images(parts)
    assert len(pixels) == 1 and pixels[0][2] > 240 and pixels[0][0] < 10
    assert 'unavailable' not in str(parts)

    # Host-side injection happens after Runner planning. Test a real selected PDF page
    # and provenance caption together, not a synthetic Runner message estimate.
    async def count(selected):
        return 60 + sum(
            23 if p.type == 'image_base64' else 7 for m in selected if isinstance(m.content, list) for p in m.content
        )

    assert _images(await _resolve(d, query, page, (RequestBudget(128, 16, 30), count))) == pixels
    assert await _resolve(d, query, page, (RequestBudget(128, 16, 29), count)) == json.dumps(page)
    # Query results also supply the page when the passage itself has no unique anchor.
    hit = {'id': 'c2', 'metadata': {'file_id': file.uuid}, 'content': [{'page': 2, 'text': 'Terminal'}]}
    vision.remember_hits(query, d.kb_id, [hit])
    assert _images(await _resolve(d, query, [hit])) == pixels
    result = {'kb_id': d.kb_id, 'chunk_id': 'c2', 'document_id': file.uuid, 'text': 'Terminal'}
    assert _images(await _resolve(d, query, {'results': [result]})) == pixels
    assert isinstance(await _resolve(d, query, {'results': [{**result, 'kb_id': 'other'}]}), str)


async def test_pdf_text_does_not_bind_literal_images_and_unsupported_pdfs_fall_back(documents, monkeypatch):  # noqa: F811
    d = documents
    parse = document_images.markdown_with_pdf_images
    reserved = 'kb-image:art_' + 'a' * 32
    raw = _pdf([('Ticket ' + reserved + ' data:image/png;base64,YQ==', (10, 20, 30))])
    md, images = await parse(d.ap, d.context, raw)
    assert reserved not in md and 'base64' not in md and len(images) == 1
    assert await parse(d.ap, d.context, _pdf([('Ticket', None)])) == (None, set())
    assert await parse(d.ap, d.context, b'%PDF-invalid') == (None, set())
    monkeypatch.setattr(document_images, 'MAX_IMAGES', 0)
    assert await parse(d.ap, d.context, raw) == (None, set())


def _section(i, color):
    buf = io.BytesIO()
    Image.new('RGB', (32, 32), color).save(buf, 'PNG')
    data = base64.b64encode(buf.getvalue()).decode()
    return f'Section {i}\n![image](data:image/png;base64,{data})'


async def test_restore_reports_conflict_if_another_editor_evicts_the_selected_image(documents, monkeypatch):  # noqa: F811
    from langbot.pkg.api.http.service.knowledge_documents import DocumentConflict

    d = documents
    service = d.ap.knowledge_service
    first = await service.create_document(d.context, d.kb_id, 'guide', _section(1, 'red'))
    key = (d.context, d.kb_id, first['file_id'])
    await service.save_document(*key, 1, 'second')
    await service.save_document(*key, 2, 'third')
    editor = replace(d.context, principal=replace(d.context.principal, account_uuid=str(uuid4())))
    snapshot = service._snapshot

    async def race(*args):
        target = await snapshot(*args)
        await service.save_document(*key, 3, 'fourth')
        return target

    with monkeypatch.context() as patch:
        patch.setattr(service, '_snapshot', race)
        with pytest.raises(DocumentConflict):
            await service.restore_document_version(editor, d.kb_id, first['file_id'], 1, 3)
    assert (await service.read_document(*key))['markdown'] == 'fourth'


async def test_revision_eviction_releases_only_unreferenced_file_images(documents, monkeypatch):  # noqa: F811
    d = documents
    service, store = d.ap.knowledge_service, d.ap.artifact_service
    editor = replace(d.context, principal=replace(d.context.principal, account_uuid=str(uuid4())))
    first = await service.create_document(
        d.context, d.kb_id, 'guide', '\n'.join(_section(i, color) for i, color in enumerate(('red', 'blue', 'green')))
    )
    file_id = first['file_id']
    expired, shared, reused = document_images._REFERENCE.findall(first['markdown'])
    other = await service.create_document(d.context, d.kb_id, 'other', f'![shared](kb-image:{shared})')
    key = (d.context, d.kb_id, file_id)
    second = await service.save_document(*key, 1, _section(2, 'purple'))
    third = await service.save_document(*key, 2, _section(3, 'orange'))
    (middle,) = document_images._REFERENCE.findall(second['markdown'])
    (recent,) = document_images._REFERENCE.findall(third['markdown'])
    next_text = f'![again](kb-image:{reused})'

    async def pins():
        result = await d.ap.persistence_mgr.execute_async(
            sa.select(ArtifactReference.artifact_id).where(
                ArtifactReference.workspace_uuid == d.context.workspace_uuid,
                ArtifactReference.holder_type == 'knowledge_image',
                ArtifactReference.holder_id == file_id,
            )
        )
        return set(result.scalars())

    # Fail after a real release, when the version counter and history rows have already changed.
    release = store.release_document_images

    async def interrupt(*args, **kwargs):
        await release(*args, **kwargs)
        raise RuntimeError('interrupted image cleanup')

    with monkeypatch.context() as patch:
        patch.setattr(store, 'release_document_images', interrupt)
        with pytest.raises(RuntimeError, match='interrupted image cleanup'):
            await service.save_document(editor, d.kb_id, file_id, 3, next_text)
    assert await service.read_document(*key) == third
    assert (await service.read_document_version(*key, 1))['markdown'] == first['markdown']
    assert await pins() == {expired, shared, reused, middle, recent}
    assert (await store.get(d.context, expired))['expires_at'] is None

    clock = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    monkeypatch.setattr(artifacts, '_now', lambda: clock)
    monkeypatch.setattr(artifact_references, 'utc_now', lambda: clock)
    await service.save_document(editor, d.kb_id, file_id, 3, next_text)
    assert await pins() == {reused, middle, recent}
    for image_id in (reused, middle, recent):
        assert (await service.read_document_image(editor, d.kb_id, image_id, file_id))['content']
    for image_id in (expired, shared):
        with pytest.raises(FileNotFoundError):
            await service.read_document_image(editor, d.kb_id, image_id, file_id)
    assert (await service.read_document_image(editor, d.kb_id, shared, other['file_id']))['content']
    assert (await store.get(d.context, shared))['expires_at'] is None
    expires = (await store.get(d.context, expired))['expires_at']
    assert datetime.fromisoformat(expires) == clock.replace(tzinfo=timezone.utc) + timedelta(hours=24)

    # The oldest remaining image survives by becoming the new head even for a different editor.
    restored = await service.restore_document_version(editor, d.kb_id, file_id, 2, 4)
    assert restored['version'] == 5 and restored['markdown'] == second['markdown']
    assert await pins() == {reused, middle, recent}
    foreign = replace(editor, workspace=replace(editor.workspace, workspace_uuid=str(uuid4())))
    with pytest.raises(WorkspaceNotFoundError):
        await service.restore_document_version(foreign, d.kb_id, file_id, 3, 5)
    with pytest.raises(WorkspaceNotFoundError):
        await service.read_document_image(foreign, d.kb_id, middle, file_id)
    assert await service.read_document(*key) == restored
    clock += timedelta(hours=23)
    await service.edit_document(*key, 5, 'Section 2', 'Updated')
    assert await pins() == {reused, middle}
    assert (await store.get(d.context, expired))['expires_at'] == expires
    clock += timedelta(hours=1)
    with pytest.raises(artifacts.ArtifactError) as gone:
        await store.get(d.context, expired)
    assert gone.value.status_code == 410
    assert (await service.read_document_image(editor, d.kb_id, middle, file_id))['content']


async def test_duplicate_captions_prioritize_anchor_share_slots_and_signal_omission(documents):  # noqa: F811
    d = documents
    create = d.ap.knowledge_service.create_document
    md = '\n\n'.join(_section(i, c) for i, c in enumerate(['black', 'yellow', 'red', 'blue'], 1))
    a = await create(d.context, d.kb_id, 'manual.md', md)
    b = await create(d.context, d.kb_id, 'separate.md', _section(5, 'white'))
    hits = [
        {'id': 'c4', 'metadata': {'file_id': a['file_id']}, 'content': [{'text': 'Section 4\nimage'}]},
        {'id': 'c5', 'metadata': {'file_id': b['file_id']}, 'content': [{'text': 'Section 5\nimage'}]},
    ]
    query = SimpleNamespace()
    vision.remember_hits(query, d.kb_id, hits)
    # An adapter truncated or rewrote the text but kept the result identity.
    payload = [{**hit, 'content': [{'text': '…'}]} for hit in hits]
    parts = await _resolve(d, query, payload)
    pixels = _images(parts)
    assert len(pixels) == 3
    assert pixels[0][2] > 240 and pixels[0][0] < 10
    assert min(pixels[1]) > 240
    assert 'unavailable' in parts[-1].text


async def test_local_agent_accepts_only_unambiguous_truncated_passages_in_rank_order():
    common = 'Long introductory paragraph for a timetable'
    hits = [
        vision._Hit('kb', 'one', 'a', common + ' north'),
        vision._Hit('kb', 'two', 'b', common + ' south'),
        vision._Hit('kb', 'three', 'c', 'third'),
    ]

    def selected(*contents):
        body = {'type': 'langbot_retrieved_context', 'data': {'chunks': [{'content': t} for t in contents]}}
        return [hit.file_id for hit in vision._selected(hits, json.dumps(body), False)]

    assert selected(common + '…') == []
    assert selected('third', common + ' so…') == ['three', 'two']
    assert list(vision._selected(hits, '[{"metadata": {"file_id": "two"}, "id": "a"}]', True)) == []


@pytest.mark.parametrize('convert', [True, False])
@pytest.mark.parametrize('extension', ['pdf', 'docx'])
async def test_office_images_reopen_in_first_revision(documents, artifact_replicas, convert, extension):  # noqa: F811
    """Core owns the bytes. The engine supplies placement and receives references only."""
    import zipfile
    from unittest.mock import AsyncMock

    d = documents
    runtime, tasks, _ = await setup(artifact_replicas, kb_id=d.kb_id)
    runtime.knowledge_base_entity.knowledge_engine_plugin_id = LANGRAG_PLUGIN_ID
    runtime.knowledge_base_entity.retrieval_mode = 'full_text'
    d.ap.rag_runtime_service = RAGRuntimeService(d.ap)
    d.ap.rag_mgr.get_knowledge_base_by_uuid.return_value = runtime
    d.ap.plugin_connector.list_knowledge_engines = AsyncMock(
        return_value=[{'plugin_id': LANGRAG_PLUGIN_ID, 'capabilities': ['parsed_markdown']}]
    )
    if extension == 'docx':
        png = io.BytesIO()
        Image.new('RGB', (10, 10), 'blue').save(png, format='PNG')
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('word/media/image1.png', png.getvalue())
            z.writestr('word/media/image2.png', png.getvalue())
        raw = archive.getvalue()
    else:
        raw = _pdf([('Example', (0, 0, 255))])

    def ingest(_, request):
        metadata = request['file_object']['metadata']
        extra = metadata.get('extra', {})
        result = {'status': 'completed', 'document_id': metadata['document_id']}
        if not extra.get('return_markdown'):
            assert not convert and not request.get('parsed_content') and not extra.get('docx_image_refs')
            return result
        assert bool(extra.get('parse_only')) == (not convert)
        if extension == 'docx':
            refs = extra['docx_image_refs']
            assert refs['word/media/image1.png'] == refs['word/media/image2.png']
            text = 'Before ![](' + refs['word/media/image1.png'] + ') after'
        else:
            assert extra['enrich_document_images']
            text = request['parsed_content']['text']
        return {**result, 'metadata': {'markdown': 'Layout\n\n' + text, 'enriched_document_images': True}}

    d.ap.plugin_connector.call_rag_ingest.side_effect = ingest
    upload = await d.ap.artifact_service.create(d.context, 'figure.' + extension, raw)
    await runtime.store_artifact(d.context, upload['id'], convert_to_markdown=convert)
    await tasks[0]
    (file,) = await rows(runtime)
    assert file.status == 'completed'
    assert file.document_version == int(convert)
    assert bool(file.artifact_id) != convert
    if not convert:
        original = await d.ap.knowledge_service.read_file_original(d.context, d.kb_id, file.uuid)
        assert original['content'] == raw
    doc = await d.ap.knowledge_service.read_document(d.context, d.kb_id, file.uuid)
    assert doc['version'] == 1 and doc['markdown'].startswith('Layout')
    (image_id,) = document_images._REFERENCE.findall(doc['markdown'])
    response = await d.client.get(f'{d.url}/images/{image_id}?file_id={file.uuid}', headers=d.headers)
    assert response.status_code == 200
    assert Image.open(io.BytesIO(await response.get_data())).convert('RGB').getpixel((0, 0)) == (0, 0, 255)
    assert (await d.ap.knowledge_service.read_document(d.context, d.kb_id, file.uuid)) == doc
    assert d.ap.plugin_connector.call_rag_ingest.await_count == (1 if convert else 2)


async def test_word_conversion_limits_bindings_and_retains_incomplete_source():
    first, second = 'art_' + '1' * 32, 'art_' + '2' * 32

    def images():
        return document_images.UploadImages(
            ids={first, second},
            docx_refs={'word/media/a.png': 'kb-image:' + first, 'word/media/b.png': 'kb-image:' + second},
        )

    legacy = images()
    assert await legacy.finish({'markdown': 'old engine'}) == 'old engine'
    assert legacy.keep_original and not legacy.ids
    partial = images()
    receipt = {'markdown': f'![](kb-image:{first})', 'enriched_document_images': True}
    await partial.finish(receipt)
    assert partial.keep_original and partial.ids == {first}
    with pytest.raises(document_images.InvalidImage):
        await images().finish({**receipt, 'markdown': '![](kb-image:art_' + '3' * 32 + ')'})
