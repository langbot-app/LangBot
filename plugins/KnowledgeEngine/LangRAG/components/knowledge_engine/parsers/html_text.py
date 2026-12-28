from __future__ import annotations

import asyncio
import logging
import re
from typing import Callable, Optional

from bs4 import BeautifulSoup, NavigableString, Tag

from components.offload import BoundedOffload
from ..utils import decode_text, escape_markdown_table_cell
from ..vision import ANALYZE_IMAGE_PROMPT, InvokeVision, sanitize_vision_text

logger = logging.getLogger(__name__)

_NOISE_TAGS = ('script', 'style', 'noscript', 'svg')
_NOISE_TAG_SET = frozenset(_NOISE_TAGS)
_VISION_CONCURRENCY = 5
_MD_IMAGE = re.compile(
    r'!\[(?:\\.|[^\]\\\n]){0,1024}\]\([ \t]*(?:<[^>\n]*>|[^\s)]*)(?:[ \t]+"[^"\n]*")?[ \t]*\)'
)
_MD_DATA_IMAGE_RE = re.compile(
    r'!\[(?P<alt>(?:\\.|[^\]\\\n]){0,1024})\]\([ \t]*<?data:image/[\w.+-]+;base64,(?P<b64>[A-Za-z0-9+/=\s]+)>?(?:[ \t]+"[^"\n]*")?[ \t]*\)',
    re.IGNORECASE,
)


async def parse_txt(
    file_bytes: bytes,
    filename: str,
    *,
    offload: BoundedOffload,
    decode_fn: Callable[[bytes], str] = decode_text,
) -> str:
    logger.info(f'Parsing TXT file: {filename}')
    return await offload.run(decode_fn, file_bytes)


async def parse_md(
    file_bytes: bytes,
    filename: str,
    invoke_vision: Optional[InvokeVision] = None,
    *,
    offload: BoundedOffload,
    prepared_markdown: str | None = None,
    decode_fn: Callable[[bytes], str] = decode_text,
) -> tuple[str, dict]:
    """Preserve editable Markdown source, optionally enriching inline data:image payloads via vision."""
    logger.info(f'Parsing Markdown file: {filename}')

    def _sync():
        md_content = decode_fn(file_bytes)
        vision_tasks: list[dict] = []
        if prepared_markdown is not None:
            # The Host replaces data URLs and ZIP-relative paths in document order.
            # Only the former have locally readable bytes. Never dereference other URLs.
            supplied = list(_MD_IMAGE.finditer(prepared_markdown))
            original = list(_MD_IMAGE.finditer(md_content))
            if invoke_vision is not None and len(original) == len(supplied):
                for before, after in zip(original, supplied):
                    match = _MD_DATA_IMAGE_RE.fullmatch(before.group())
                    if match and 'kb-image:art_' in after.group():
                        vision_tasks.append({'at': after.end(), 'image_b64': match['b64']})
            return prepared_markdown, {'has_images': True, 'images_count': len(supplied)}, vision_tasks

        image_count = 0
        if invoke_vision is not None and 'data:image/' in md_content.lower():
            parts: list[str] = []
            start = 0
            for idx, match in enumerate(_MD_DATA_IMAGE_RE.finditer(md_content), start=1):
                image_count += 1
                alt = (match.group('alt') or '').strip()
                image_b64 = re.sub(r'\s+', '', match.group('b64') or '')
                placeholder = f'[图片: Markdown图片{idx}]'
                replacement = placeholder if not alt else f'{placeholder} {alt}'
                if image_b64:
                    vision_tasks.append({'placeholder': placeholder, 'image_b64': image_b64})
                parts.append(md_content[start:match.start()])
                parts.append(replacement)
                start = match.end()
            if image_count:
                parts.append(md_content[start:])
                md_content = ''.join(parts)
        metadata: dict = {'has_images': image_count > 0}
        if image_count:
            metadata['images_count'] = image_count
        return md_content, metadata, vision_tasks

    full_text, extra_metadata, vision_tasks = await offload.run(_sync)
    full_text, vision_stats = await _apply_inline_image_vision(full_text, vision_tasks, invoke_vision)
    extra_metadata.update(vision_stats)
    return full_text, extra_metadata


async def parse_html(
    file_bytes: bytes,
    filename: str,
    invoke_vision: Optional[InvokeVision] = None,
    *,
    offload: BoundedOffload,
    decode_fn: Callable[[bytes], str] = decode_text,
) -> tuple[str, dict]:
    logger.info(f'Parsing HTML file: {filename}')

    def _sync():
        html_content = decode_fn(file_bytes)
        soup = BeautifulSoup(html_content, 'html.parser')
        for s in soup(_NOISE_TAGS):
            s.decompose()
        vision_tasks, image_count = _prepare_inline_images(soup, enable_vision=invoke_vision is not None)
        container = soup.body if soup.body else soup
        text_parts = _extract_structured_text(container)
        full_text = re.sub(r'\n\s*\n', '\n\n', '\n'.join(text_parts)).strip()
        metadata = {
            'has_images': image_count > 0,
        }
        if image_count:
            metadata['images_count'] = image_count
        return full_text, metadata, vision_tasks

    full_text, extra_metadata, vision_tasks = await offload.run(_sync)
    full_text, vision_stats = await _apply_inline_image_vision(full_text, vision_tasks, invoke_vision)
    extra_metadata.update(vision_stats)
    return full_text, extra_metadata


def _prepare_inline_images(soup: BeautifulSoup, enable_vision: bool) -> tuple[list[dict], int]:
    vision_tasks = []
    images = soup.find_all('img')
    for idx, img in enumerate(images, start=1):
        src = (img.get('src') or '').strip()
        alt = (img.get('alt') or '').strip()
        placeholder = f'[图片: HTML图片{idx}]'
        replacement = placeholder if not alt else f'{placeholder} {alt}'
        if enable_vision and src.startswith('data:image/') and ',' in src:
            image_b64 = src.split(',', 1)[1].strip()
            if image_b64:
                vision_tasks.append({
                    'placeholder': placeholder,
                    'image_b64': image_b64,
                })
        img.replace_with(replacement)
    return vision_tasks, len(images)


async def _apply_inline_image_vision(
    full_text: str,
    vision_tasks: list[dict],
    invoke_vision: Optional[InvokeVision],
) -> tuple[str, dict]:
    if invoke_vision is None:
        return full_text, {}

    semaphore = asyncio.Semaphore(_VISION_CONCURRENCY)

    async def _call_vision(task: dict) -> tuple[dict, str, bool]:
        async with semaphore:
            try:
                raw_vision_text = await invoke_vision(task['image_b64'], ANALYZE_IMAGE_PROMPT)
                return task, raw_vision_text, False
            except Exception as e:
                logger.warning(f'Inline image vision call failed: {e}')
                return task, '', True

    results = await asyncio.gather(*(_call_vision(task) for task in vision_tasks))
    described_count = 0
    failed_count = 0
    # Insert in reverse order to keep source offsets valid.
    for task, raw_vision_text, failed in reversed(results):
        if failed:
            failed_count += 1
            continue
        vision_text = sanitize_vision_text(raw_vision_text)
        if not vision_text:
            continue
        if 'at' in task:
            if 'kb-image:' in vision_text or 'data:image/' in vision_text.lower():
                failed_count += 1
                continue
            at = task['at']
            full_text = full_text[:at] + f' [图片描述: {vision_text}]' + full_text[at:]
        else:
            full_text = full_text.replace(task['placeholder'], f'[图片描述: {vision_text}]', 1)
        described_count += 1

    return full_text, {
        'vision_used': described_count > 0,
        'vision_tasks_count': len(vision_tasks),
        'vision_images_described_count': described_count,
        'vision_failed_count': failed_count,
    }


def _extract_structured_text(container) -> list[str]:
    """Extract content in document order without flattening nested structure."""
    text_parts: list[str] = []

    def walk(node) -> None:
        if isinstance(node, NavigableString):
            text = str(node).strip()
            if text:
                text_parts.append(text)
            return

        if not isinstance(node, Tag):
            return

        name = (node.name or '').lower()
        if name in _NOISE_TAG_SET:
            return

        if name in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}:
            text = node.get_text(separator=' ', strip=True)
            if text:
                level = int(name[1])
                text_parts.append('#' * level + ' ' + text)
            return

        if name == 'p':
            text = node.get_text(separator=' ', strip=True)
            if text:
                text_parts.append(text)
            return

        if name == 'li':
            text = node.get_text(separator=' ', strip=True)
            if text:
                text_parts.append(f'* {text}')
            return

        if name == 'pre':
            code_block = node.get_text().strip()
            if code_block:
                text_parts.append(f'```\n{code_block}\n```')
            return

        if name == 'table':
            table_str = _extract_table(node)
            if table_str:
                text_parts.append(table_str)
            return

        for child in node.children:
            walk(child)

    for child in container.children:
        walk(child)
    return text_parts


def _extract_table(table_element) -> str:
    """Convert a BeautifulSoup table element into a Markdown table string."""
    headers = None
    rows = []
    for tr in table_element.find_all('tr'):
        th_cells = [escape_markdown_table_cell(th.get_text(separator=' ', strip=True)) for th in tr.find_all('th')]
        td_cells = [escape_markdown_table_cell(td.get_text(separator=' ', strip=True)) for td in tr.find_all('td')]
        if headers is None and th_cells:
            headers = th_cells + td_cells
            continue
        cells = td_cells or th_cells
        if cells:
            rows.append(cells)

    if not headers and not rows:
        return ''

    if not headers:
        headers = rows[0]
        rows = rows[1:]

    col_count = max(len(headers), *(len(row) for row in rows)) if rows else len(headers)
    headers = _pad_table_row(headers, col_count)
    lines = [
        '| ' + ' | '.join(headers) + ' |',
        '| ' + ' | '.join(['---'] * col_count) + ' |',
    ]

    for row_cells in rows:
        lines.append('| ' + ' | '.join(_pad_table_row(row_cells, col_count)) + ' |')

    return '\n'.join(lines)


def _pad_table_row(row: list[str], col_count: int) -> list[str]:
    return row + [''] * (col_count - len(row)) if len(row) < col_count else row[:col_count]
