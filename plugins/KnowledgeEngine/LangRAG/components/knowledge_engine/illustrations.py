"""Preserve the Host's authorized image links while enriching an initial upload."""

from __future__ import annotations

import re

from langbot_plugin.api.entities.builtin.rag.models import TextSection

_IMAGE_REFERENCE = re.compile(r'!\[\]\(kb-image:art_[0-9a-f]{32}\)')
_PAGE = re.compile(r'^<!-- PAGE:(\d+) -->\n', re.MULTILINE)
_PLACEHOLDER = re.compile(r'^\[图片: 第\d+页-图片\d+\]$', re.MULTILINE)


def illustrated_pages(parsed: str, count: int, prepared: str) -> tuple[str, list[TextSection]]:
    """Match by page number, including scanned pages for which no text was extracted."""
    originals = prepared.split('\f')
    if len(originals) != count:
        raise ValueError('Mismatched page count for illustrated PDF')
    blocks = _PAGE.split(parsed)
    content = dict(zip(blocks[1::2], blocks[2::2]))
    pages = []
    for number, original in enumerate(originals, 1):
        text = _PLACEHOLDER.sub('', content.get(str(number), '')).strip()
        # Only Core can assign a reference. Ignore any such literals from the PDF or OCR.
        if not text or 'kb-image:' in text or 'data:image/' in text.lower() or '\f' in text:
            pages.append(original.strip())
            continue
        links = _IMAGE_REFERENCE.findall(original)
        pages.append('\n\n'.join([text, *links]))
    return '\n\n\f\n\n'.join(pages), [
        TextSection(page=number, content=page) for number, page in enumerate(pages, 1)
    ]
