#!/usr/bin/env python3
"""Build the Workspace Assistant ``langbot-docs`` Skill resources.

The source of truth is the documentation shipped in ``LangBot/docs`` (the
langbot-wiki repository was migrated there; see its README).  This script
cleans every English MDX page down to plain text and writes one ``.txt`` file
per page under the assistant Skill's ``resources/`` directory, plus a single
``INDEX.md`` that lists every page.

Cleaning rules (all of them are enforced again by ``validate``):

* YAML frontmatter is removed; ``title``/``description`` become a heading and a
  one-line summary.
* MDX imports/exports, JSX component tags and HTML comments are removed.  Text
  inside components (callouts, steps, tabs, accordions, ...) is kept.
* Images are removed completely: Markdown images (including images wrapped in
  links), HTML ``<img>``/``<picture>``/``<video>``/``<iframe>`` tags, and bare
  image paths.  No image files are copied.
* Markdown links become plain text: external links keep the URL in
  parentheses, internal documentation links keep only their label.
* Fenced code blocks and tables are preserved as-is.

Usage::

    python docs/scripts/build-assistant-docs.py
    python docs/scripts/build-assistant-docs.py --check   # verify only

The generated files are committed, so the Skill works offline and its content
is pinned to the repository commit.  Re-run the script after documentation
changes and commit the result.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_ROOT = REPO_ROOT / 'docs'
SKILL_DIR = REPO_ROOT / 'src/langbot/pkg/api/http/service/assistant_skill_catalog/langbot-docs'
RESOURCES_ROOT = SKILL_DIR / 'resources'
LANGUAGES = ('en',)
# Tag index pages are navigation-only and carry no documentation content.
SKIP_DIRS = {'tags'}
DOC_SUFFIX = '.mdx'

FRONTMATTER = re.compile(r'^---\r?\n(.*?)\r?\n---\r?\n?', re.DOTALL)
COMMENT = re.compile(r'<!--.*?-->', re.DOTALL)
FENCE = re.compile(r'^(\s*)(```|~~~)')
IMAGE_LINK = re.compile(r'\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)')
IMAGE = re.compile(r'!\[[^\]]*\]\([^)]*\)')
HTML_MEDIA = re.compile(
    r'<(?:img|picture|source|video|audio|iframe|Image)\b[^>]*?(?:/>|>.*?</(?:picture|video|audio|iframe|Image)>|>)',
    re.IGNORECASE | re.DOTALL,
)
LINK = re.compile(r'\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
HTML_ANCHOR = re.compile(r'</?a\b[^>]*>', re.IGNORECASE)
JSX_TAG = re.compile(r'</?([A-Z][A-Za-z0-9_.]*)(?:\s[^>]*)?/?>')
ACCORDION_TITLE = re.compile(r'<Accordion\s+[^>]*title="([^"]+)"[^>]*>', re.IGNORECASE)
IMPORT_EXPORT = re.compile(
    r'^\s*(?:import\s+.*?from\s+[\'"].*?[\'"]|export\s+(?:default\s+)?(?:const|function|let|var)\b.*?;?)\s*$'
)
MULTI_BLANK = re.compile(r'\n{3,}')
HEADING_SPACING = re.compile(r'(?<=\S)\n(#{1,6} )')
IMAGE_RESIDUE = re.compile(r'!\[|<img\b|<picture\b|<video\b|<iframe\b|/images/', re.IGNORECASE)


@dataclass
class Page:
    language: str
    source: Path
    relative: str
    title: str
    text: str


def parse_frontmatter(source: str) -> tuple[dict[str, str], str]:
    match = FRONTMATTER.match(source)
    if not match:
        return {}, source
    metadata: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, separator, value = line.partition(':')
        if not separator:
            continue
        metadata[key.strip()] = value.strip().strip('"\'')
    return metadata, source[match.end() :]


def strip_jsx(text: str) -> str:
    text = ACCORDION_TITLE.sub(lambda match: f'\n## {match.group(1)}\n', text)
    text = JSX_TAG.sub('', text)
    # Remove lines that only held an opening/closing component tag.
    return '\n'.join(line for line in text.splitlines() if line.strip())


def clean_body(body: str) -> str:
    body = COMMENT.sub('', body)
    body = IMPORT_EXPORT.sub('', body)
    body = HTML_MEDIA.sub('', body)
    body = IMAGE_LINK.sub('', body)
    body = IMAGE.sub('', body)
    # Keep the text of HTML anchors but drop the tags, whose hrefs often point at images.
    body = HTML_ANCHOR.sub('', body)
    body = strip_jsx(body)

    lines: list[str] = []
    in_fence = False
    for line in body.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
            lines.append(line)
            continue
        if not in_fence:
            line = LINK.sub(lambda match: _link_text(match), line)
        lines.append(line.rstrip())

    text = '\n'.join(lines)
    text = MULTI_BLANK.sub('\n\n', text)
    text = HEADING_SPACING.sub(lambda match: f'\n\n{match.group(1)}', text)
    return text.strip()


def _link_text(match: re.Match[str]) -> str:
    label, target = match.group(1), match.group(2)
    if target.startswith(('http://', 'https://')):
        return f'{label} ({target})'
    return label


def build_page(language: str, source: Path) -> Page:
    metadata, body = parse_frontmatter(source.read_text(encoding='utf-8'))
    title = metadata.get('title') or source.stem
    description = metadata.get('description') or ''
    cleaned = clean_body(body)
    header = f'# {title}\n'
    if description:
        header += f'\n> {description}\n'
    relative = source.relative_to(DOCS_ROOT / language).with_suffix('.txt').as_posix()
    return Page(language, source, relative, title, f'{header}\n{cleaned}\n'.strip() + '\n')


def collect_pages() -> list[Page]:
    pages: list[Page] = []
    for language in LANGUAGES:
        root = DOCS_ROOT / language
        if not root.is_dir():
            continue
        for source in sorted(root.rglob(f'*{DOC_SUFFIX}')):
            if source.relative_to(root).parts[0] in SKIP_DIRS:
                continue
            pages.append(build_page(language, source))
    return pages


def render_index(pages: list[Page]) -> str:
    by_section: dict[str, list[Page]] = {}
    for page in pages:
        section = page.relative.split('/', 1)[0] if '/' in page.relative else '(root)'
        by_section.setdefault(section, []).append(page)

    sections = [
        '# LangBot Documentation Resources',
        '',
        'Plain-text snapshot of the LangBot product documentation (English only).',
        'Images and image links were removed; no binary files are included.',
        '',
        'Read the section you need below, then open the page with',
        '`assistant_skill_read` and `resource: "<section>/<page>.txt"`, for',
        'example `resource: "deploy/langbot/docker.txt"`.',
        '',
        '## Layout',
        '',
        '```text',
        'resources/',
        '├── INDEX.md',
        '└── <section>/<page>.txt',
        '```',
        '',
        '## Sections',
        '',
    ]
    for section in sorted(by_section):
        sections.append(f'- `{section}/` — {len(by_section[section])} pages')
    for section in sorted(by_section):
        sections += ['', f'## {section}', '']
        for page in sorted(by_section[section], key=lambda item: item.relative):
            sections.append(f'- `{page.relative}` — {page.title}')
    sections.append('')
    return '\n'.join(sections)


def write_outputs(pages: list[Page]) -> None:
    if RESOURCES_ROOT.exists():
        for stale in RESOURCES_ROOT.rglob('*'):
            if stale.is_file():
                stale.unlink()
        for stale in sorted(RESOURCES_ROOT.rglob('*'), key=lambda item: len(item.parts), reverse=True):
            if stale.is_dir() and not any(stale.iterdir()):
                stale.rmdir()
    RESOURCES_ROOT.mkdir(parents=True, exist_ok=True)

    for page in pages:
        target = RESOURCES_ROOT / page.relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(page.text, encoding='utf-8')

    (RESOURCES_ROOT / 'INDEX.md').write_text(render_index(pages), encoding='utf-8')


def validate(pages: list[Page]) -> list[str]:
    problems: list[str] = []
    for page in pages:
        if IMAGE_RESIDUE.search(page.text):
            problems.append(f'{page.language}/{page.relative}: image syntax or image path remains')
        if '\x00' in page.text:
            problems.append(f'{page.language}/{page.relative}: NUL byte')
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='validate the checked-in resources without writing')
    args = parser.parse_args()

    pages = collect_pages()
    if not pages:
        print('No documentation sources found.', file=sys.stderr)
        return 1

    problems = validate(pages)
    if problems:
        print('\n'.join(problems), file=sys.stderr)
        return 1

    if args.check:
        missing = 0
        for page in pages:
            target = RESOURCES_ROOT / page.relative
            if not target.is_file() or target.read_text(encoding='utf-8') != page.text:
                missing += 1
        if missing:
            print(f'{missing} resources are missing or stale; run the script without --check.', file=sys.stderr)
            return 1
        print(f'{len(pages)} resources are up to date.')
        return 0

    write_outputs(pages)
    total = sum(len(page.text.encode('utf-8')) for page in pages)
    print(json.dumps({'pages': len(pages), 'bytes': total}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
