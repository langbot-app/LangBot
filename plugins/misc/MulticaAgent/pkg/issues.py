"""Expand Multica issue identifiers (``LANG-123``) mentioned in group messages.

Pure helpers: configuration parsing, identifier matching and card rendering. The
identifier prefix is never configured here; it is the ``issue_prefix`` of the
Multica workspace bound to the group.
"""

from __future__ import annotations

import re
import typing
from urllib.parse import quote

from pkg.endpoint import endpoint
from pkg.errors import MulticaConfigError
from pkg.i18n import get_text
from pkg.multica_client import is_uuid

MAX_ISSUES_PER_MESSAGE = 3
MAX_SUMMARY_CHARS = 200
ANY_GROUP = "*"

# Multica prefixes are 1-10 characters of A-Z0-9. ASCII lookarounds, not \b: Chinese
# text may touch the identifier ("看下LANG-123的进度"), while branch names
# ("fix-LANG-123", "LANG-123-retry") and longer words must not match.
_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9]{1,10})-([1-9][0-9]{0,8})(?![A-Za-z0-9_]|-[A-Za-z0-9])")

_KNOWN_STATUSES = ("backlog", "todo", "in_progress", "in_review", "done", "blocked", "cancelled")
_KNOWN_PRIORITIES = ("urgent", "high", "medium", "low")


def workspaces_for_group(entries: typing.Any, group_id: typing.Any, default_workspace: str) -> list[str]:
    """Workspace UUIDs whose issues may be shown in ``group_id``.

    Each entry is ``<group id>`` (the default workspace) or
    ``<group id>=<workspace uuid>``. ``*`` stands for every group without an entry of
    its own. No matching entry means the feature is off for the group.
    """
    specific: list[str] = []
    fallback: list[str] = []
    for entry in entries or []:
        group, _, workspace = str(entry).partition("=")
        group, workspace = group.strip(), workspace.strip() or default_workspace
        if group == str(group_id):
            target = specific
        elif group == ANY_GROUP:
            target = fallback
        else:
            continue
        if not is_uuid(workspace):
            raise MulticaConfigError("issue lookup has a group without a valid workspace UUID")
        if workspace not in target:
            target.append(workspace)
    return specific or fallback


def find_identifiers(text: str) -> list[tuple[str, str]]:
    """Unique ``(PREFIX, number)`` candidates in order of appearance."""
    return list(dict.fromkeys((m.group(1).upper(), m.group(2)) for m in _IDENTIFIER.finditer(text)))


def summarize(description: typing.Any, limit: int = MAX_SUMMARY_CHARS) -> str:
    """One-line plain-text excerpt of a Markdown description."""
    text = str(description or "")
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    # Headings ("## Background") only label sections; the excerpt is better without them.
    text = re.sub(r"^\s*(```.*|#{1,6}\s.*|>\s?|[-*+]\s+(\[[ xX]\]\s+)?)", " ", text, flags=re.M)
    text = re.sub(r"\*\*|__|`", "", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def issue_url(app_url: str, slug: typing.Any, identifier: str) -> str:
    """Web link of an issue, or an empty string when links are disabled."""
    app_url = str(app_url or "").strip()
    if not app_url or not slug:
        return ""
    return f"{endpoint(app_url).rstrip('/')}/{quote(str(slug), safe='')}/issues/{quote(identifier, safe='')}"


def render_issue(issue: dict[str, typing.Any], identifier: str, url: str, language: str) -> str:
    """Text card: identifier, title, status line, description excerpt and link."""
    lines = [f"📌 {identifier} {' '.join(str(issue.get('title') or '').split())}".rstrip()]

    facts = []
    status = str(issue.get("status") or "")
    # Workspaces can define their own statuses; those carry a display name.
    label = str(issue.get("status_name") or "")
    if not label:
        label = get_text(language, f"issue.status.{status}") if status in _KNOWN_STATUSES else status
    if label:
        facts.append(get_text(language, "issue.status", value=label))
    priority = str(issue.get("priority") or "")
    if priority in _KNOWN_PRIORITIES:
        facts.append(get_text(language, "issue.priority", value=get_text(language, f"issue.priority.{priority}")))
    if issue.get("due_date"):
        facts.append(get_text(language, "issue.due", value=str(issue["due_date"])[:10]))
    if facts:
        lines.append(" · ".join(facts))

    summary = summarize(issue.get("description"))
    if summary:
        lines.append(summary)
    if url:
        lines.append(url)
    return "\n".join(lines)
