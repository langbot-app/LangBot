"""Shared utilities for skill file parsing."""

import re

import yaml


def parse_frontmatter(content: str) -> tuple[dict, str]:
    """Parse YAML frontmatter from markdown content.

    Expects format:
        ---
        name: my-skill
        description: Does something
        ---
        # Actual instructions...

    Returns:
        Tuple of (metadata dict, remaining content)
    """
    match = re.match(r'^\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)', content, re.MULTILINE | re.DOTALL)
    if match is None:
        return {}, content

    frontmatter_str = match[1].strip()
    instructions = content[match.end() :].strip()

    try:
        metadata = yaml.safe_load(frontmatter_str) or {}
    except yaml.YAMLError:
        metadata = {}

    if not isinstance(metadata, dict):
        metadata = {}

    return metadata, instructions
