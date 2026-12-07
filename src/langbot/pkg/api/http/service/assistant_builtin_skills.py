"""Immutable Skills shipped specifically with the Workspace Assistant.

This catalog is intentionally independent of Workspace/Agent Skill persistence.
Add built-in assistant guidance here; do not source it from ``ap.skill_mgr``.
"""

from dataclasses import dataclass
from importlib.resources import files
from pathlib import PurePosixPath
import re


@dataclass(frozen=True)
class BuiltinSkill:
    name: str
    description: str
    instructions: str
    resources: int = 0


SKILL_ROOT = files(__package__).joinpath('assistant_skill_catalog')
_SKILL_DIRS = tuple(sorted(item for item in SKILL_ROOT.iterdir() if item.is_dir()))
RESOURCE_SUFFIXES = {'.md', '.txt'}


def _iter_files(directory):
    for item in directory.iterdir():
        if item.is_dir():
            yield from _iter_files(item)
        else:
            yield item


def _count_resources(directory) -> int:
    resources = directory.joinpath('resources')
    if not resources.is_dir():
        return 0
    return sum(1 for item in _iter_files(resources) if item.is_file())


def _load_skill(directory):
    content = directory.joinpath('SKILL.md').read_text(encoding='utf-8')
    match = re.search(r'^description:\s*["\']?(.+?)["\']?\s*$', content, re.MULTILINE)
    description = match.group(1) if match else directory.name
    return BuiltinSkill(directory.name, description, content, _count_resources(directory))


BUILTIN_SKILLS = tuple(_load_skill(directory) for directory in _SKILL_DIRS)
_SKILLS_BY_NAME = {skill.name: skill for skill in BUILTIN_SKILLS}


def list_builtin_skills() -> list[dict[str, str | int]]:
    return [
        {'name': skill.name, 'description': skill.description, 'resources': skill.resources} for skill in BUILTIN_SKILLS
    ]


def _resource_path(name: str, resource: str):
    if name not in _SKILLS_BY_NAME:
        raise ValueError('Unknown built-in Skill')
    if not isinstance(resource, str):
        raise ValueError('Unknown Skill resource')
    normalized = resource.replace('\\', '/').strip()
    parts = PurePosixPath(normalized).parts
    if (
        not normalized
        or '\x00' in normalized
        or normalized.startswith('/')
        or not parts
        or any(part in ('', '.', '..') for part in parts)
    ):
        raise ValueError('Unknown Skill resource')
    if PurePosixPath(normalized).suffix.lower() not in RESOURCE_SUFFIXES:
        raise ValueError('Unsupported Skill resource type')
    candidate = SKILL_ROOT.joinpath(name, 'resources').joinpath(*parts)
    if not candidate.is_file():
        raise ValueError('Unknown Skill resource')
    return candidate


def read_builtin_skill(
    name: str,
    start_line: int = 1,
    max_lines: int = 80,
    resource: str | None = None,
) -> dict[str, str | int | bool]:
    skill = _SKILLS_BY_NAME.get(name)
    if skill is None:
        raise ValueError('Unknown built-in Skill')
    # Results name the main file "SKILL.md"; a model paging on passes that name back.
    if resource is None or resource == 'SKILL.md':
        text = skill.instructions
        resource_name = 'SKILL.md'
    else:
        text = _resource_path(name, resource).read_text(encoding='utf-8')
        resource_name = resource
    lines = text.splitlines()
    start = max(0, start_line - 1)
    end = min(len(lines), start + max_lines)
    return {
        'name': skill.name,
        'resource': resource_name,
        'content': '\n'.join(lines[start:end]),
        'start_line': start + 1,
        'next_line': end + 1 if end < len(lines) else 0,
        'has_more': end < len(lines),
    }


def render_builtin_skills() -> str:
    """Render the assistant-owned Skill index; full contents are loaded on demand."""
    lines = [
        'Built-in Workspace Assistant Skills (read-only, shipped with LangBot).',
        'Select relevant Skills yourself. Use assistant_skill_list to discover and assistant_skill_read to load one.',
        'A Skill with resources > 0 also bundles files; pass resource="INDEX.md" to assistant_skill_read to browse them.',
    ]
    for skill in BUILTIN_SKILLS:
        lines.append(f'- {skill.name}: {skill.description}')
    return '\n'.join(lines)
