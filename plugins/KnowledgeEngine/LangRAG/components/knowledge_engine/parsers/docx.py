from __future__ import annotations

import asyncio
import base64
import io
import logging
import re

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from components.offload import BoundedOffload
from ..utils import count_words, escape_markdown_table_cell
from ..vision import ANALYZE_IMAGE_PROMPT, InvokeVision, sanitize_vision_text

logger = logging.getLogger(__name__)

_DOCX_HEADING_RE = re.compile(r'(?:Heading|标题)\s*(\d+)', re.IGNORECASE)
_VISION_CONCURRENCY = 5
_IMAGE_REF = re.compile(r'kb-image:art_[0-9a-f]{32}')
_VML_IMAGE = '{urn:schemas-microsoft-com:vml}imagedata'
# Elements around text that belongs to the document: content controls, tracked insertions, links and
# fields. Deleted text is in w:del and w:moveFrom, which are left out.
_WRAPPERS = frozenset(
    qn(f'w:{name}')
    for name in ('sdt', 'sdtContent', 'ins', 'moveTo', 'hyperlink', 'smartTag', 'fldSimple', 'customXml')
)
# NUL cannot occur in the source XML. Resolve all tokens in one pass after OCR.
_IMAGE_TOKEN = re.compile(r'\x00(\d+)\x00')


def _children(parent, *names: str):
    """The children with these names, also those inside a wrapper, in document order."""
    tags = {qn(name) for name in names}
    for child in parent:
        if child.tag in tags:
            yield child
        elif child.tag in _WRAPPERS and not _is_table_of_contents(child):
            yield from _children(child, *names)


def _is_table_of_contents(block) -> bool:
    gallery = block.find(f'{qn("w:sdtPr")}/{qn("w:docPartObj")}/{qn("w:docPartGallery")}')
    return gallery is not None and gallery.get(qn('w:val')) == 'Table of Contents'


async def parse_docx(
    file_bytes: bytes,
    filename: str,
    invoke_vision: InvokeVision | None = None,
    *,
    offload: BoundedOffload,
    image_refs: dict[str, str] | None = None,
) -> tuple[str, dict]:
    """Keep inline images at their document positions, independently of optional OCR."""
    logger.info('Parsing DOCX file: %s', filename)
    refs = image_refs or {}

    def _sync():
        doc = Document(io.BytesIO(file_bytes))
        parts = []
        has_tables = False
        placements = []
        vision_inputs = {}

        def image(rel_id, in_table):
            # Only resolve embedded parts in this document. Never read a linked URL.
            part = doc.part.related_parts.get(rel_id)
            if part is None or not part.content_type.startswith('image/'):
                return ''
            name = str(part.partname).lstrip('/')
            ref = refs.get(name)
            link = f'![]({ref})' if isinstance(ref, str) and _IMAGE_REF.fullmatch(ref) else ''
            if invoke_vision is not None and name not in vision_inputs:
                vision_inputs[name] = base64.b64encode(part.blob).decode('ascii')
            placements.append((name, link, in_table))
            return f'\x00{len(placements)}\x00'

        def paragraph(block, in_table=False):
            para = Paragraph(block, doc)
            # w:r can contain text both before and after a drawing. Iterating
            # paragraph runs and appending all pictures afterwards loses this order.
            values = []
            for run in _children(block, 'w:r'):
                for child in run:
                    if child.tag == qn('w:t'):
                        values.append(child.text or '')
                    elif child.tag == qn('w:tab'):
                        values.append('\t')
                    elif child.tag in (qn('w:br'), qn('w:cr')):
                        values.append('\n')
                    elif child.tag == qn('w:noBreakHyphen'):
                        values.append('-')
                    elif child.tag in (qn('w:drawing'), qn('w:pict')) or child.tag.endswith('}AlternateContent'):
                        # AlternateContent may include both DrawingML and a VML fallback.
                        blips = list(child.iter(qn('a:blip')))
                        if blips:
                            values.extend(image(blip.get(qn('r:embed')), in_table) for blip in blips)
                        else:
                            values.extend(image(item.get(qn('r:id')), in_table) for item in child.iter(_VML_IMAGE))
            text = ''.join(values).strip()
            if not text or in_table:
                return text
            style = para.style.name if para.style else ''
            heading = _DOCX_HEADING_RE.match(style.strip())
            if heading:
                return '#' * max(1, min(int(heading[1]), 6)) + ' ' + text
            return '* ' + text if 'List' in style else text

        for block in _children(doc.element.body, 'w:p', 'w:tbl'):
            if block.tag == qn('w:p'):
                text = paragraph(block)
                if text:
                    parts.append(text)
            else:
                has_tables = True
                table = _docx_table_to_markdown(block, paragraph)
                if table:
                    parts.append(table if refs else '\n' + table + '\n')

        # The rich editor round-trips Markdown blocks with blank lines. Keep
        # legacy plain-text spacing for Hosts that do not bind DOCX media.
        separator = '\n\n' if refs else '\n'
        return separator.join(parts).strip(), has_tables, placements, vision_inputs

    text, has_tables, placements, vision_inputs = await offload.run(_sync)
    metadata = {'has_tables': has_tables, 'has_images': bool(placements)}
    if placements:
        metadata['images_count'] = len(placements)
    descriptions = {}
    if invoke_vision is not None:
        semaphore = asyncio.Semaphore(_VISION_CONCURRENCY)

        async def describe(data):
            async with semaphore:
                try:
                    caption = sanitize_vision_text(await invoke_vision(data, ANALYZE_IMAGE_PROMPT))
                    if 'kb-image:' in caption or 'data:image/' in caption.lower():
                        return None
                    return caption
                except Exception as exc:
                    logger.warning('DOCX image vision call failed (%s)', type(exc).__name__)
                    return None

        results = await asyncio.gather(*(describe(data) for data in vision_inputs.values()))
        descriptions = dict(zip(vision_inputs, results))
        metadata.update(
            vision_used=any(results),
            vision_tasks_count=len(results),
            vision_images_described_count=sum(bool(result) for result in results),
            vision_failed_count=results.count(None),
        )

    def render_image(match):
        index = int(match[1])
        name, link, in_table = placements[index - 1]
        caption = descriptions.get(name)
        if caption:
            if in_table:
                caption = escape_markdown_table_cell(caption)
            return f'{link} [图片描述: {caption}]'.strip()
        # Older Hosts do not send image handles. Keep their searchable fallback.
        return link or f'[图片: 文档图片{index}]'

    text = _IMAGE_TOKEN.sub(render_image, text)
    metadata['word_count'] = count_words(text)
    return text, metadata


def _docx_rows(table, paragraph):
    """Walk physical cells to keep merged content once and nested tables in order."""
    for row in _children(table, 'w:tr'):
        cells = []
        for cell in _children(row, 'w:tc'):
            blocks = []
            for child in _children(cell, 'w:p', 'w:tbl'):
                if child.tag == qn('w:p'):
                    text = paragraph(child, in_table=True)
                    if text:
                        blocks.append(text)
                else:
                    blocks.extend(' | '.join(values) for values in _docx_rows(child, paragraph))
            cells.append(' '.join(blocks))
        if cells:
            yield cells


def _docx_table_to_markdown(table, paragraph) -> str:
    """Pad to the widest row, including when the first row is merged."""
    rows = list(_docx_rows(table, paragraph))
    if not rows:
        return ''
    width = max(map(len, rows))
    lines = []
    for row in rows:
        cells = [escape_markdown_table_cell(cell) for cell in row]
        cells.extend([''] * (width - len(cells)))
        lines.append('| ' + ' | '.join(cells) + ' |')
    lines.insert(1, '| ' + ' | '.join(['---'] * width) + ' |')
    return '\n'.join(lines)
