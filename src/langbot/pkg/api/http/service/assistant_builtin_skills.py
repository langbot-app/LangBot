"""Immutable Skills shipped specifically with the Workspace Assistant.

This catalog is intentionally independent of Workspace/Agent Skill persistence.
Add built-in assistant guidance here; do not source it from ``ap.skill_mgr``.
"""

from dataclasses import dataclass
from importlib.resources import files
import re


@dataclass(frozen=True)
class BuiltinSkill:
    name: str
    description: str
    instructions: str


SKILL_ROOT = files(__package__).joinpath('assistant_skill_catalog')
_SKILL_DIRS = tuple(sorted(item for item in SKILL_ROOT.iterdir() if item.is_dir()))


def _load_skill(directory):
    content = directory.joinpath('SKILL.md').read_text(encoding='utf-8')
    match = re.search(r'^description:\s*["\']?(.+?)["\']?\s*$', content, re.MULTILINE)
    description = match.group(1) if match else directory.name
    return BuiltinSkill(directory.name, description, content)


BUILTIN_SKILLS = tuple(_load_skill(directory) for directory in _SKILL_DIRS)
_SKILLS_BY_NAME = {skill.name: skill for skill in BUILTIN_SKILLS}


def list_builtin_skills() -> list[dict[str, str]]:
    return [{'name': skill.name, 'description': skill.description} for skill in BUILTIN_SKILLS]


def read_builtin_skill(name: str, start_line: int = 1, max_lines: int = 80) -> dict[str, str | int | bool]:
    skill = _SKILLS_BY_NAME.get(name)
    if skill is None:
        raise ValueError('Unknown built-in Skill')
    lines = skill.instructions.splitlines()
    start = max(0, start_line - 1)
    end = min(len(lines), start + max_lines)
    return {
        'name': skill.name,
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
    ]
    for skill in BUILTIN_SKILLS:
        lines.append(f'- {skill.name}: {skill.description}')
    return '\n'.join(lines)
