"""Workflow drafts while a model is still writing them.

The arguments of a drafting tool arrive as fragments of JSON. They are scanned
once, character by character; every finished step is parsed on its own and gets
a version, so a reader asks for what changed since it last looked. The step
being written is completed on demand, for display only.
"""

from __future__ import annotations

import json
import re

from ....workflow.graph import CATALOG
from ...graph_secrets import redact_graph

DRAFT_TOOLS = ('check_workflow', 'save_workflow')
_KEPT = ('workflow_uuid', 'remove', 'edges')
#: Longer texts of a step still being written are cut; the finished step has all of it.
_PARTIAL_TEXT = 2000
_HALF_ESCAPE = re.compile(
    r'((?:^|[^\\])(?:\\\\)*)\\u(?:[0-9a-fA-F]{0,3}|[dD][89abAB][0-9a-fA-F]{2}(?:\\(?:u[0-9a-fA-F]{0,3})?)?)$'
)


def complete_json(text: str):
    """The value a truncated JSON text has so far, or None."""
    closers: list[str] = []
    in_string = escaped = False
    # The last place everything before it is complete, and what is open there.
    safe, safe_closers = 0, []
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in '{[':
            closers.append('}' if char == '{' else ']')
            safe, safe_closers = index + 1, list(closers)
        elif char in '}]':
            if closers:
                closers.pop()
        elif char == ',':
            safe, safe_closers = index, list(closers)
    ended = text
    if in_string:
        if escaped:
            ended = ended[:-1]
        # Half of an escape, also of one that takes two.
        ended = _HALF_ESCAPE.sub(r'\1', ended) + '"'
    for candidate, open_ in ((ended, closers), (text[:safe], safe_closers)):
        try:
            return json.loads(candidate + ''.join(reversed(open_)))
        except ValueError:
            continue
    return None


def _public(node):
    return redact_graph({'nodes': [node], 'edges': []})['nodes'][0]


def _valid(node) -> bool:
    return (
        isinstance(node, dict)
        and isinstance(node.get('id'), str)
        and node.get('type') in CATALOG
        and isinstance(node.get('config'), dict)
    )


class LiveDraft:
    """One drafting call, as far as it has been written."""

    def __init__(self, call_id: str):
        self.id = call_id
        self.version = 0
        self.done = False
        self._nodes: dict[str, tuple[int, dict]] = {}
        self._values: dict[str, tuple[int, object]] = {}
        self._text = ''
        self._at = 0
        self._stack: list[str] = []
        self._string = self._escaped = self._broken = False
        self._string_start = 0
        self._key: str | None = None
        self._value_start: int | None = None
        self._node_start: int | None = None

    def feed(self, fragment: str) -> None:
        self._text += fragment
        self.version += 1
        if self._broken:
            return
        try:
            self._scan()
        except (ValueError, IndexError, TypeError):
            # Shown again when the call is complete and repaired by whoever sent it.
            self._broken = True

    def _scan(self) -> None:
        text, stack = self._text, self._stack
        for index in range(self._at, len(text)):
            char = text[index]
            if self._string:
                if self._escaped:
                    self._escaped = False
                elif char == '\\':
                    self._escaped = True
                elif char == '"':
                    self._string = False
                    if len(stack) == 1 and self._key is None:
                        self._key = json.loads(text[self._string_start : index + 1])
                continue
            if len(stack) == 1 and self._key is not None and self._value_start is None and char not in ' \t\r\n:':
                self._value_start = index
            if char == '"':
                self._string, self._string_start = True, index
            elif char in '{[':
                stack.append(char)
                if char == '{' and len(stack) == 3 and self._key == 'nodes':
                    self._node_start = index
            elif char in '}]':
                stack.pop()
                if len(stack) == 2 and self._node_start is not None:
                    self._add(json.loads(text[self._node_start : index + 1]))
                    self._node_start = None
                elif not stack:
                    self._close(index)
            elif char == ',' and len(stack) == 1:
                self._close(index)
        self._at = len(text)

    def _close(self, index: int) -> None:
        if self._key in _KEPT and self._value_start is not None:
            self._set(self._key, json.loads(self._text[self._value_start : index]))
        self._key = self._value_start = None

    def _set(self, key, value) -> None:
        if value is not None and self._values.get(key, (0, None))[1] != value:
            self._values[key] = (self.version, value)

    def _add(self, node) -> None:
        if not _valid(node):
            return
        node = _public(node)
        if self._nodes.get(node['id'], (0, None))[1] != node:
            self._nodes[node['id']] = (self.version, node)

    def finish(self, arguments: dict) -> None:
        """What was finally asked for, references to earlier drafts resolved."""
        self.version += 1
        self._broken = True
        self.done = True
        for key in _KEPT:
            self._set(key, arguments.get(key))
        for node in arguments.get('nodes') or []:
            self._add(node)

    def _writing(self) -> dict | None:
        if self._broken or self._node_start is None:
            return None
        node = complete_json(self._text[self._node_start :])
        if not isinstance(node, dict) or not isinstance(node.get('id'), str) or node.get('type') not in CATALOG:
            return None
        config = node.get('config') if isinstance(node.get('config'), dict) else {}
        # Lists and objects may lack what a finished one has; plain values can be shown as they grow.
        shown = {
            key: value[:_PARTIAL_TEXT] if isinstance(value, str) else value
            for key, value in config.items()
            if isinstance(value, (str, int, float, bool))
        }
        name = node.get('name')
        return _public(
            {'id': node['id'], 'type': node['type'], 'name': name if isinstance(name, str) else '', 'config': shown}
        )

    def changes(self, since: int = 0) -> dict | None:
        """What a reader that saw version ``since`` does not know yet."""
        if self.version <= since:
            return None
        return {
            'id': self.id,
            'version': self.version,
            'done': self.done,
            'nodes': [node for version, node in self._nodes.values() if version > since],
            'writing': self._writing(),
            **{key: value for key, (version, value) in self._values.items() if version > since},
        }


def advance(draft: LiveDraft | None, data: dict) -> LiveDraft:
    """The draft after another piece of a call; a new call starts a new draft."""
    if draft is None or draft.id != data['call']:
        draft = LiveDraft(data['call'])
    if 'final' in data:
        draft.finish(data['final'])
    elif data.get('delta'):
        draft.feed(data['delta'])
    return draft
