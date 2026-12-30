"""Real LangRAG and SDK data contracts with local Host storage and vision fixtures."""

import base64
import io
from unittest.mock import AsyncMock

import pymupdf
import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.rag import ParseResult

from test_langrag_mutations import context
from test_shared_state import StorageFixture, bind, load_plugin

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
LINK = 'kb-image:art_' + '1' * 32


async def setup_upload(filename, raw, supplied=None, vision=True):
    pc, ec = load_plugin('LangRAG')
    plugin = bind(pc, StorageFixture())
    await plugin.initialize()
    plugin.get_knowledge_file_stream = AsyncMock(return_value=raw)
    plugin.invoke_llm = AsyncMock(return_value=Message(role='assistant', content='OCR fixture'))
    plugin.vector_upsert = AsyncMock()
    engine = ec()
    engine.plugin = plugin
    ctx = context()
    ctx.file_object.storage_path = 'artifact:doc'
    ctx.file_object.metadata.filename = filename
    ctx.file_object.metadata.file_size = len(raw)
    ctx.file_object.metadata.extra = {'return_markdown': True}
    ctx.parsed_content = ParseResult(text=supplied) if supplied is not None else None
    ctx.creation_settings = {'enable_vision': vision, 'vision_llm_model_uuid': 'kb-model'}
    return engine, ctx


@pytest.mark.asyncio
@pytest.mark.parametrize('vision', [False, 'false', True])
async def test_direct_image_uses_only_enabled_kb_model(vision):
    engine, ctx = await setup_upload('photo.png', PNG, vision=vision)
    result = await engine.ingest(ctx)
    assert result.status.value == 'completed', result.error_message
    engine.plugin.get_knowledge_file_stream.assert_awaited_once_with('artifact:doc')
    if vision is True:
        model, messages = engine.plugin.invoke_llm.await_args.args
        assert model == 'kb-model'
        assert base64.b64decode(messages[0].content[0].image_base64) == PNG
        assert messages[0].content[1].type == 'text'
        assert result.metadata['markdown'] == 'OCR fixture'
        report = await engine.plugin.telemetry.snapshot()
        assert report['counters']['parsing.vision_images_described_count'] == 1
        assert report['recent']['ingest'][0]['parsing']['vision_used'] is True
        assert 'kb-model' not in repr(report)
        assert 'OCR fixture' not in repr(report)
    else:
        engine.plugin.invoke_llm.assert_not_called()
        assert result.metadata['markdown'] == '[图片文件: photo.png]'


@pytest.mark.asyncio
async def test_previous_host_and_edits_never_read_or_replace_prepared_content():
    supplied = f'Edited text\n![diagram]({LINK})'
    engine, ctx = await setup_upload('scan.pdf', b'missing', supplied)
    result = await engine.ingest(ctx)
    assert result.status.value == 'completed', result.error_message
    assert result.metadata == {'markdown': supplied}
    engine.plugin.get_knowledge_file_stream.assert_not_called()
    engine.plugin.invoke_llm.assert_not_called()
    assert engine.plugin.vector_upsert.await_args.kwargs['documents'] == ['Edited text\ndiagram']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [True, False])
async def test_inline_ocr_keeps_prepared_image_links_and_no_bytes_in_index(failure):
    prepared = f'Intro\n![diagram]({LINK})\nTail'
    raw = prepared.replace(LINK, 'data:image/png;base64,' + base64.b64encode(PNG).decode()).encode()
    engine, ctx = await setup_upload('scan.md', raw, prepared)
    ctx.file_object.metadata.extra['enrich_document_images'] = True
    if failure:
        engine.plugin.invoke_llm.side_effect = TimeoutError()
    result = await engine.ingest(ctx)
    assert result.status.value == 'completed', result.error_message
    assert result.metadata['enriched_document_images'] is True
    assert result.metadata['markdown'] == (
        prepared if failure else prepared.replace('\nTail', ' [图片描述: OCR fixture]\nTail')
    )
    assert 'kb-image:' not in repr(engine.plugin.vector_upsert.call_args)
    assert 'data:image/' not in repr(engine.plugin.vector_upsert.call_args)
    engine.plugin.invoke_llm.assert_awaited_once()
    stats = (await engine.plugin.telemetry.snapshot())['recent']['ingest'][0]['parsing']
    assert stats['vision_failed_count'] == int(failure)


@pytest.mark.asyncio
async def test_pdf_ocr_preserves_page_anchors_and_searchable_text():
    prepared = f'Ticket\n\n\f\n\n![]({LINK})'
    with pymupdf.open() as doc:
        doc.new_page().insert_text((72, 72), 'Ticket')
        page = doc.new_page()
        page.insert_image(page.rect, stream=PNG)
        raw = doc.tobytes()
    engine, ctx = await setup_upload('scan.pdf', raw, prepared)
    ctx.file_object.metadata.extra['enrich_document_images'] = True
    result = await engine.ingest(ctx)
    assert result.status.value == 'completed', result.error_message
    assert result.metadata['enriched_document_images'] is True
    first, second = result.metadata['markdown'].split('\f')
    assert first.strip() == 'Ticket'
    assert second.strip() == f'OCR fixture\n\n![]({LINK})'
    engine.plugin.invoke_llm.assert_awaited_once()
    chunks = engine.plugin.vector_upsert.await_args.kwargs
    assert [m['page'] for m in chunks['metadata']] == [1, 2]
    assert [text.strip() for text in chunks['documents']] == ['Ticket', 'OCR fixture']
    assert 'kb-image:' not in repr(chunks)
    assert (await engine.plugin.telemetry.snapshot())['counters']['parsing.vision_scanned_pages_count'] == 1


@pytest.mark.asyncio
async def test_optional_layout_failure_keeps_host_text_and_links():
    prepared = f'Host fallback\n![]({LINK})'
    engine, ctx = await setup_upload('scan.pdf', b'truncated', prepared)
    ctx.file_object.metadata.extra['enrich_document_images'] = True
    result = await engine.ingest(ctx)
    assert result.status.value == 'completed', result.error_message
    assert result.metadata == {'markdown': prepared}
    assert engine.plugin.vector_upsert.await_args.kwargs['documents'] == ['Host fallback\n']


def illustrated_docx():
    """Use the same embedded media part in a paragraph and two table cells."""
    from docx import Document
    from docx.shared import Inches

    document = Document()
    document.add_heading('Assembly guide', level=1)
    run = document.add_paragraph().add_run('Before ')
    run.add_picture(io.BytesIO(PNG), width=Inches(1))
    run.add_text(' after')
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = 'Label'
    table.cell(0, 1).text = 'Diagram'
    table.cell(1, 0).paragraphs[0].add_run('Panel ').add_picture(io.BytesIO(PNG), width=Inches(1))
    nested = table.cell(1, 1).add_table(rows=1, cols=1)
    nested.cell(0, 0).paragraphs[0].add_run('Port ').add_picture(io.BytesIO(PNG), width=Inches(1))
    document.add_paragraph('Done')
    data = io.BytesIO()
    document.save(data)
    return data.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize('vision', ['off', 'on', 'error'])
async def test_docx_keeps_image_positions_with_or_without_ocr(vision):
    engine, ctx = await setup_upload('guide.docx', illustrated_docx(), vision=vision != 'off')
    ctx.file_object.metadata.extra['docx_image_refs'] = {'word/media/image1.png': LINK}
    if vision == 'error':
        engine.plugin.invoke_llm.side_effect = TimeoutError()
    result = await engine.ingest(ctx)
    assert result.status.value == 'completed', result.error_message
    text = result.metadata['markdown']
    illustration = f'![]({LINK})'
    assert text.count(illustration) == 3, text
    assert result.metadata['enriched_document_images'] is True
    if vision == 'on':
        illustration += ' [图片描述: OCR fixture]'
    assert text.startswith(f'# Assembly guide\n\nBefore {illustration} after\n\n| Label | Diagram |')
    assert f'| Panel {illustration} | Port {illustration} |' in text
    assert text.endswith('Done')
    if vision == 'off':
        engine.plugin.invoke_llm.assert_not_called()
    else:
        engine.plugin.invoke_llm.assert_awaited_once()
    assert 'kb-image:' not in repr(engine.plugin.vector_upsert.call_args)
    assert 'data:image/' not in repr(engine.plugin.vector_upsert.call_args)


@pytest.mark.asyncio
async def test_docx_without_image_handles_keeps_legacy_fallback():
    engine, ctx = await setup_upload('guide.docx', illustrated_docx(), vision=False)
    result = await engine.ingest(ctx)
    assert result.status.value == 'completed', result.error_message
    assert 'enriched_document_images' not in result.metadata
    text = result.metadata['markdown']
    assert 'Before [图片: 文档图片1] after' in text
    assert '| Panel [图片: 文档图片2] | Port [图片: 文档图片3] |' in text
    assert 'kb-image:' not in text
    engine.plugin.invoke_llm.assert_not_called()
