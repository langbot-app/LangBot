"""What product telemetry learns about the workspace assistant: how turns went and what they made.

The same rules as ``workflow_usage``: codes, buckets and counts only, never
conversation text, names, arguments, results or the user's feedback note.
"""

from __future__ import annotations

import json

from ....telemetry import usage
from ...application.operation_docs import OPERATION_DOCS
from .assistant_builtin_skills import list_builtin_skills
from .assistant_disclosure import is_write
from .assistant_tools import TOOLS
from .workflow_usage import SECONDS, never_raises

# The end of an assistant turn as an outcome: waiting for the user is not a failure.
_TURN_OUTCOMES = {'ready': 'ok', 'approval': 'ok', 'choice': 'ok', 'paused': 'failed', 'failed': 'failed'}
# What the verb of an operation id does to its resource. Others, such as tests and runs, make nothing.
_ACTIONS = {
    verb: action
    for action, verbs in {
        'create': 'create copy install upload import add store',
        'update': 'update configure upsert set enable disable upgrade restore apply bind write pause resume publish',
        'delete': 'delete remove uninstall archive',
    }.items()
    for verb in verbs.split()
}


def output_of(name, arguments, result) -> tuple[str, str, int] | None:
    """What one successful tool call made or changed: its kind, the change and how many."""
    if name == 'start_workflow':
        return 'workflow', 'create', 1
    if name == 'save_workflow':
        return 'workflow', 'update' if arguments.get('workflow_uuid') else 'create', 1
    if name == 'export_files':
        files = result.get('files')
        return ('artifact', 'create', len(files)) if isinstance(files, list) and files else None
    if name == 'workspace_call' and is_write(name, arguments):
        operation = arguments.get('operation_id')
        if operation not in OPERATION_DOCS:
            return None
        # `workflow.table.create` made a `workflow.table`, `plugin.install.github` a `plugin`.
        kind, *rest = operation.split('.')
        for segment in rest:
            action = _ACTIONS.get(segment.split('_')[0])
            if action:
                return kind, action, 1
            kind = f'{kind}.{segment}'
    return None


def _loaded(text) -> dict:
    try:
        value = json.loads(text or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@never_raises
def assistant_turn(ap, context, row, conversation, *, stopped, official) -> None:
    """One finished turn of the workspace assistant, from the record it leaves."""
    workspace = context.workspace_uuid
    models = [step for step in row['steps'] if step['type'] == 'model']
    tools = [step for step in row['steps'] if step['type'] == 'tool']
    outcome = 'cancelled' if stopped else _TURN_OUTCOMES.get(row['status'], 'failed')
    usage.inc(
        ap,
        workspace,
        'assistant.turn',
        kind=row['kind'],
        end='stopped' if stopped else row['status'],
        outcome=outcome,
        err='' if outcome != 'failed' else row['error'] or '',
    )
    usage.inc(
        ap,
        workspace,
        'assistant.size',
        rounds=usage.bucket(len(models), (1, 2, 6, 16), ('0', '1', '<=5', '<=15', '>15')),
        tools=usage.bucket(len(tools), (1, 2, 6, 21), ('0', '1', '<=5', '<=20', '>20')),
        dur=usage.bucket((row['ended_at'] - row['started_at']).total_seconds(), *SECONDS),
    )
    for direction in ('input', 'output'):
        # Thousands, rounded up: a counter carries at most a million per report.
        usage.inc(ap, workspace, 'assistant.ktokens', -(-row[f'{direction}_tokens'] // 1000), dir=direction)
    for step in models:
        status = 'ok' if step['status'] == 'success' else 'cancelled' if step['error'] == 'cancelled' else 'failed'
        usage.inc(
            ap,
            workspace,
            'assistant.model',
            source='official' if official else 'own',
            outcome=status,
            err='' if status != 'failed' else step['error'] or '',
        )
    calls = {
        call.get('id'): call.get('function') or {}
        for message in conversation['messages']
        for call in message.get('tool_calls') or []
    }
    results = {
        message.get('tool_call_id'): message.get('content')
        for message in row['messages']
        if message.get('role') == 'tool'
    }
    skills = {skill['name'] for skill in list_builtin_skills()}
    for step in tools:
        function = calls.get(step['call_id']) or {}
        name, arguments = function.get('name'), _loaded(function.get('arguments'))
        status = {'ok': 'ok', 'denied': 'denied'}.get(step['status'], 'failed')
        usage.inc(ap, workspace, 'assistant.tool', tool=name if name in TOOLS else 'other', outcome=status)
        if name == 'workspace_call':
            operation = arguments.get('operation_id')
            known = isinstance(operation, str) and operation in OPERATION_DOCS
            usage.inc(ap, workspace, 'assistant.operation', operation=operation if known else 'other', outcome=status)
        if status != 'ok':
            continue
        if name == 'assistant_skill_read':
            skill = arguments.get('name')
            usage.inc(ap, workspace, 'assistant.skill', skill=skill if skill in skills else 'other')
        made = output_of(name, arguments, _loaded(results.get(step['call_id'])))
        if made:
            usage.inc(ap, workspace, 'assistant.output', made[2], type=made[0], action=made[1])
