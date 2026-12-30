"""Validate Markdown images before indexing. Pin bytes only with a committed document."""

import asyncio
import base64
import binascii
import hashlib
import io
import logging
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from itertools import islice
from urllib.parse import unquote

import sqlalchemy as sa
from PIL import Image

from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.storage.artifact_reader import pdf_read_limits
from langbot.pkg.storage.artifacts import MAX_ARTIFACT_BYTES

logger = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 25_000_000
MAX_IMAGES = 32
MAX_TOTAL = 40 * 1024 * 1024
MAX_PDF_IMAGE_PAGES = 100
_SCAN_STEP = 64 * 1024
HOLDER = 'knowledge_image'
IMAGE_ID = re.compile(r'art_[0-9a-f]{32}')
_FORMATS = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp', 'GIF': 'image/gif'}
# Destinations of inline Markdown images, including angle-delimited paths and titles.
_DESTINATION = re.compile(r'!\[(?:\\.|[^\]\\\n]){0,1024}\]\([ \t]*(?:<(?P<angle>[^>\r\n]+)>|(?P<dest>[^\s)]+))')
_DATA = re.compile(r'data:image/[\w.+-]+;base64,([a-z0-9+/]+=*)', re.IGNORECASE)
_REFERENCE = re.compile(r'kb-image:(art_[0-9a-f]{32})\b')


class InvalidImage(ValueError):
    code = 'knowledge_invalid_image'
    status_code = 400


class ImageTooLarge(InvalidImage):
    code = 'knowledge_image_too_large'
    status_code = 413


class ImageBudget(ImageTooLarge):
    code = 'knowledge_image_budget'


def _inspect(content: bytes, decode: bool) -> str:
    if len(content) > MAX_IMAGE_BYTES:
        raise ImageTooLarge('Images must be at most 10 MiB.')
    try:
        with Image.open(io.BytesIO(content), formats=list(_FORMATS)) as image:
            if image.width * image.height > MAX_PIXELS or max(image.size) > 32768:
                raise ImageTooLarge('Images are limited to 25 million pixels and 32768 pixels per side.')
            if getattr(image, 'is_animated', False):
                raise InvalidImage('Use a single-frame image.')
            mime = _FORMATS[image.format]
            if decode:
                image.load()
            return mime
    except InvalidImage:
        raise
    except Image.DecompressionBombError as exc:
        raise ImageTooLarge('Image exceeds the pixel limit.') from exc
    except (OSError, ValueError, SyntaxError, KeyError, EOFError, OverflowError) as exc:
        raise InvalidImage('Expected a valid PNG, JPEG, WebP or single-frame GIF.') from exc


async def inspect_image(ap, content: bytes, *, decode=True) -> str:
    # A decoded 25 MP RGBA image alone can occupy 100 MB. Bound concurrent decoding.
    gate = ap.__dict__.setdefault('_knowledge_image_gate', asyncio.Semaphore(2))
    async with gate:
        return await asyncio.to_thread(_inspect, content, decode)


async def create_image(ap, context, content: bytes) -> dict:
    mime = await inspect_image(ap, content)
    return await ap.artifact_service.create(context, 'image.' + mime.split('/')[1], content, mime, knowledge_image=True)


def _decode_image(match):
    try:
        return base64.b64decode(match[1], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidImage('Invalid Base64 image.') from exc


def _relative_path(document: str, destination: str) -> str | None:
    path = unquote(re.split(r'[?#]', destination, maxsplit=1)[0]).replace('\\', '/')
    if not path or path.startswith('/') or ':' in path:
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(document), path))
    return None if path == '..' or path.startswith('../') else path


def _has_image_marker(content: bytes | str) -> bool:
    # A single large regex search holds the GIL even in a worker thread.
    # Overlap windows so a marker split across the boundary still matches.
    pattern = (
        re.compile(rb'data:image/|kb-image:', re.I)
        if isinstance(content, bytes)
        else re.compile(r'data:image/|kb-image:', re.I)
    )
    return _has_marker(content, pattern)


def _has_marker(content, pattern) -> bool:
    overlap = len('data:image/') - 1
    return any(
        pattern.search(content, start, start + _SCAN_STEP + overlap) for start in range(0, len(content), _SCAN_STEP)
    )


def _image_matches(markdown: str, prefix: str, pattern: re.Pattern[str]):
    candidate = re.compile(re.escape(prefix), pattern.flags)
    start = 0
    while start < len(markdown):
        # Only limit the literal search. Payloads and word boundaries need the full text.
        stop = start + _SCAN_STEP
        hit = candidate.search(markdown, start, stop + len(prefix) - 1)
        if not hit:
            start = stop
        elif match := pattern.match(markdown, hit.start()):
            yield match
            start = match.end()
        else:
            start = hit.start() + 1


async def _scan_images(markdown: str, prefix: str, pattern: re.Pattern[str]):
    # Batch dense matches without collecting the entire document.
    matches = _image_matches(markdown, prefix, pattern)
    while batch := await asyncio.to_thread(list, islice(matches, 64)):
        for match in batch:
            yield match


def markdown_with_images(raw: bytes, archive) -> str | None:
    """Leave ordinary files on the engine's existing decoding path."""
    if raw.startswith((b'\xff\xfe\0\0', b'\0\0\xfe\xff')):
        return raw.decode('utf-32')
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16')
    if not archive and not _has_image_marker(raw):
        return None
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        # Existing Chinese archives may use a local encoding.
        return raw.decode('gb18030')


def _pdf_pages(raw: bytes):
    """Extract displayed raster resources only. Leave ordinary PDFs to the configured parser."""
    from pypdf import PdfReader

    if len(raw) > MAX_ARTIFACT_BYTES or not raw.startswith(b'%PDF-'):
        return []
    with pdf_read_limits(stream_bytes=MAX_IMAGE_BYTES):
        reader = PdfReader(io.BytesIO(raw), strict=True)
        if reader.is_encrypted or len(reader.pages) > MAX_PDF_IMAGE_PAGES:
            return []
        figures = []
        count = total = 0
        for page in reader.pages:
            images = page.images
            count += len(images)
            if count > MAX_IMAGES:
                raise ImageBudget('Too many embedded PDF images.')
            page_images = []
            for image in images:
                if not image.is_displayed:
                    continue
                total += len(image.data)
                if total > MAX_TOTAL:
                    raise ImageBudget('Embedded PDF images exceed the document limit.')
                _inspect(image.data, False)
                page_images.append(image.data)
            figures.append(page_images)
        if not total:
            return []

        pages = []
        size = 0
        for page, images in zip(reader.pages, figures, strict=True):
            # Literal strings in a PDF must never become bindings to unrelated artifacts.
            text = _REFERENCE.sub('', _DATA.sub('', page.extract_text() or ''))
            size += len(text.encode()) + 5 + 64 * len(images)
            if size > 4 * 1024 * 1024:
                raise ImageBudget('PDF with embedded images exceeds the Markdown limit.')
            pages.append((text, images))
        return pages


async def markdown_with_pdf_images(ap, context, raw: bytes) -> tuple[str | None, set[str]]:
    """Create temporary image artifacts; the upload transaction binds them with its Markdown."""
    gate = ap.__dict__.setdefault('_knowledge_image_gate', asyncio.Semaphore(2))
    try:
        async with gate:
            pages = await asyncio.to_thread(_pdf_pages, raw)
    except Exception as exc:
        # Image extraction is optional. The original parser still determines text/error status.
        logger.warning('Cannot extract PDF figures, using the text parser (%s)', type(exc).__name__)
        return None, set()
    if not pages:
        return None, set()

    created = {}
    markdown = []
    for text, images in pages:
        parts = [text]
        for image in images:
            digest = hashlib.sha256(image).digest()
            if digest not in created:
                created[digest] = (await create_image(ap, context, image))['id']
            parts.append(f'![](kb-image:{created[digest]})')
        markdown.append('\n\n'.join(parts))
    # A form feed lets vision select illustrations from the matched page without indexing labels.
    return '\n\n\f\n\n'.join(markdown), set(created.values())


def pdf_content(markdown: str) -> dict:
    """Index illustrated pages individually so adjacent short pages do not share a hit."""
    result: dict = {'text': markdown}
    if 'kb-image:art_' in markdown and 0 < markdown.count('\f') < MAX_PDF_IMAGE_PAGES:
        result['sections'] = [
            {'page': number, 'content': content.strip()} for number, content in enumerate(markdown.split('\f'), 1)
        ]
    return result


def _docx_media(raw: bytes) -> tuple[dict[str, bytes], bool]:
    """Read bounded package media, never document URLs or filesystem paths."""
    media = {}
    total = 0
    incomplete = False
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        parts = [
            entry for entry in archive.infolist() if entry.filename.startswith('word/media/') and not entry.is_dir()
        ]
        if len(parts) > MAX_IMAGES:
            return {}, True
        for part in parts:
            name = part.filename
            if name in media or len(name) > 512 or '/' in name[len('word/media/') :]:
                return {}, True
            if not 0 < part.file_size <= MAX_IMAGE_BYTES or total + part.file_size > MAX_TOTAL:
                incomplete = True
                continue
            data = archive.read(part)
            total += len(data)
            try:
                _inspect(data, decode=True)
            except InvalidImage:
                incomplete = True
                continue
            media[name] = data
    return media, incomplete


@dataclass
class UploadImages:
    """Temporary Core-owned images for one upload or an on-demand conversion."""

    parsed: dict | None = None
    ids: set[str] = field(default_factory=set)
    docx_refs: dict[str, str] = field(default_factory=dict)
    keep_original: bool = False

    def options(self) -> dict:
        if self.docx_refs:
            return {'docx_image_refs': self.docx_refs}
        return {'enrich_document_images': True} if self.ids else {}

    async def finish(self, receipt: dict) -> str | None:
        markdown = receipt.get('markdown')
        if not self.ids:
            return self.parsed['text'] if self.parsed is not None else markdown
        if receipt.get('enriched_document_images') is not True:
            # Older LangRAG ignores new metadata. Retain the only source of Word figures.
            if self.docx_refs:
                self.keep_original = True
                self.ids = set()
                return markdown
            return self.parsed['text']
        if not isinstance(markdown, str):
            raise InvalidImage('Missing Markdown for the uploaded images')
        if await asyncio.to_thread(_has_marker, markdown, re.compile(r'data:image/', re.I)):
            raise InvalidImage('Embedded data in parsed Markdown')
        actual = {match[1] async for match in _scan_images(markdown, 'kb-image:', _REFERENCE)}
        if not actual.issubset(self.ids) or (not self.docx_refs and actual != self.ids):
            raise InvalidImage('Unexpected image references in parsed Markdown')
        # DOCX may include unused media, headers or footers. Never grant access to unreferenced bytes.
        if actual != self.ids:
            self.keep_original = True
            self.ids = actual
        return markdown


async def prepare_upload(ap, context, file, raw: bytes, archive=None) -> UploadImages:
    if file.extension == 'docx':
        gate = ap.__dict__.setdefault('_knowledge_image_gate', asyncio.Semaphore(2))
        try:
            async with gate:
                media, incomplete = await asyncio.to_thread(_docx_media, raw)
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
            logger.warning('Cannot extract Word figures, retaining original')
            return UploadImages(keep_original=True)
        result = UploadImages(keep_original=incomplete)
        created = {}
        for name, content in media.items():
            digest = hashlib.sha256(content).digest()
            if digest not in created:
                created[digest] = (await create_image(ap, context, content))['id']
            result.docx_refs[name] = 'kb-image:' + created[digest]
        result.ids = set(created.values())
        return result
    if file.extension == 'pdf':
        text, ids = await markdown_with_pdf_images(ap, context, raw)
        return UploadImages(pdf_content(text) if text is not None else None, ids)
    markdown = await asyncio.to_thread(markdown_with_images, raw, archive)
    if markdown is None:
        return UploadImages()
    markdown, ids = await prepare_images(ap, context, file.uuid, markdown, archive=archive)
    return UploadImages({'text': markdown}, ids)


async def prepare_images(ap, context, file_id: str, markdown: str, *, archive=None) -> tuple[str, set[str]]:
    """Replace data URIs and referenced ZIP members. Never fetch a URL from the server."""
    if archive is None and not await asyncio.to_thread(_has_image_marker, markdown):
        return markdown, set()
    created = {}
    total = 0

    async def store(content: bytes) -> str:
        nonlocal total
        digest = hashlib.sha256(content).digest()
        if digest not in created:
            total += len(content)
            if len(created) >= MAX_IMAGES or total > MAX_TOTAL:
                raise ImageBudget('A document can contain up to 32 images totalling 40 MiB.')
            created[digest] = (await create_image(ap, context, content))['id']
        return 'kb-image:' + created[digest]

    if archive:
        document, members = archive
        parts, start = [], 0
        resolved = {}
        async for match in _scan_images(markdown, '![', _DESTINATION):
            lo, hi = match.span('angle' if match['angle'] else 'dest')
            path = _relative_path(document, markdown[lo:hi])
            if path not in members:
                continue
            if path not in resolved:
                resolved[path] = await store(members[path])
            parts.extend((markdown[start:lo], resolved[path]))
            start = hi
        markdown = ''.join([*parts, markdown[start:]])

    parts, start = [], 0
    async for match in _scan_images(markdown, 'data:image/', _DATA):
        content = await asyncio.to_thread(_decode_image, match)
        parts.extend((markdown[start : match.start()], await store(content)))
        start = match.end()
    markdown = ''.join([*parts, markdown[start:]])
    if await asyncio.to_thread(_has_marker, markdown, re.compile(r'data:image/', re.I)):
        raise InvalidImage('Use a valid Base64 PNG, JPEG, WebP or GIF image.')

    ids = await referenced_ids(markdown)
    if len(ids) > MAX_IMAGES:
        raise ImageBudget('A document can contain up to 32 images.')
    if not ids:
        return markdown, set()
    # Old versions remain readable, including for a different editor in the workspace.
    existing = await ap.persistence_mgr.execute_async(
        sa.select(Artifact.id, Artifact.size)
        .join(
            ArtifactReference,
            sa.and_(
                Artifact.workspace_uuid == ArtifactReference.workspace_uuid,
                Artifact.id == ArtifactReference.artifact_id,
            ),
        )
        .where(
            Artifact.workspace_uuid == context.workspace_uuid,
            ArtifactReference.holder_type == HOLDER,
            ArtifactReference.holder_id == file_id,
            Artifact.id.in_(ids),
        )
    )
    attached = {row.id: row.size for row in existing.all()}
    total += sum(attached.values())
    pending = ids.difference(attached)
    for artifact_id in sorted(pending.difference(created.values())):
        # A hand-written reference must pass owner authorization AND the same
        # format / pixel limits as a paste, even if it was uploaded via another API.
        value = await ap.artifact_service.read(context, artifact_id, max_bytes=MAX_IMAGE_BYTES)
        total += len(value['content'])
        if total > MAX_TOTAL:
            raise ImageBudget('Images exceed the 40 MiB document limit.')
        await inspect_image(ap, value['content'])
    if total > MAX_TOTAL:
        raise ImageBudget('Images exceed the 40 MiB document limit.')
    return markdown, pending


async def referenced_ids(markdown: str) -> set[str]:
    return {match[1] async for match in _scan_images(markdown, 'kb-image:', _REFERENCE)}


async def bind_images(ap, context, file_id, ids):
    for artifact_id in sorted(ids):
        await ap.artifact_service.bind_business(context, artifact_id, holder_type=HOLDER, holder_id=file_id)


async def release_images(ap, context, file_ids):
    if not file_ids:
        return
    rows = await ap.persistence_mgr.execute_async(
        sa.select(ArtifactReference.artifact_id, ArtifactReference.holder_id)
        .where(
            ArtifactReference.workspace_uuid == context.workspace_uuid,
            ArtifactReference.holder_type == HOLDER,
            ArtifactReference.holder_id.in_(file_ids),
        )
        .order_by(ArtifactReference.artifact_id)
    )
    for row in rows.all():
        await ap.artifact_service.release_business(
            context, row.artifact_id, holder_type=HOLDER, holder_id=row.holder_id
        )
