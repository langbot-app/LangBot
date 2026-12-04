"""What product telemetry learns about workflows.

Only codes LangBot defines itself leave these functions: step types, operation
ids, outcomes, size buckets and counts. Names, texts, arguments, results, ids of
resources and error messages never do, and anything unknown becomes ``other``.
Telemetry must never change what it observes, so every entry point is safe.
"""

from __future__ import annotations

import functools
from collections import Counter

from ....telemetry import resources, usage
from ....workflow.graph import CATALOG, TABLE_ACTIONS
from ...application.operation_docs import OPERATION_DOCS
from ...application.workflow_catalog import EXECUTION
from ..context import PrincipalType

# Bucket limits and labels of a duration.
SECONDS = ((1, 10, 60, 300), ('<1s', '<10s', '<60s', '<5m', '>=5m'))
# The steps of one kind that differ in what they use: config key and its known values.
_DETAILS = {
    'start': ('type', {'message', 'command', 'event', 'schedule', 'webhook'}),
    'tool': ('source', {'builtin', 'native', 'platform', 'plugin', 'mcp', 'skill'}),
    'call': ('target_type', {'agent', 'chat', 'workflow', 'event_processor'}),
    'handoff': ('target_type', {'agent', 'chat', 'workflow'}),
    'table': ('action', set(TABLE_ACTIONS)),
    'operation': ('operation', set(OPERATION_DOCS) | {f'execution.{name}' for name in EXECUTION}),
}


def never_raises(fn):
    @functools.wraps(fn)
    def observed(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None

    return observed


def _nodes(graph) -> list[dict]:
    nodes = graph.get('nodes') if isinstance(graph, dict) else None
    return [node for node in nodes or [] if isinstance(node, dict)]


def step_type(kind) -> str:
    return kind if isinstance(kind, str) and kind in CATALOG else 'other'


def step_detail(kind, config) -> str:
    """Which of LangBot's own variants a step uses; '' for steps without any."""
    if kind == 'platform':
        # Importing the Agent package loads the whole application.
        from ....agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

        key, known = 'action', PLATFORM_TOOLS_BY_NAME
    elif kind in _DETAILS:
        key, known = _DETAILS[kind]
    else:
        return ''
    value = config.get(key) if isinstance(config, dict) else None
    return value if isinstance(value, str) and value in known else 'other'


@never_raises
def workflow_run(ap, workspace, graph, trigger, steps, failures, *, error, seconds, test) -> None:
    """One finished run: counters for real runs, the walked steps on its execution chain."""
    configs = {node.get('id'): node.get('config') for node in _nodes(graph)}
    walked = []
    for step in steps:
        kind = step_type(step.get('node_type'))
        failed = step.get('status') == 'failed'
        started, finished = step.get('started_at'), step.get('finished_at')
        walked.append(
            {
                'type': kind,
                'detail': step_detail(kind, configs.get(step.get('node_id'))),
                'outcome': 'failed' if failed else 'ok',
                'ms': max(0, int((finished - started).total_seconds() * 1000)) if started and finished else 0,
                'err': failures.get(step.get('seq'), 'StepError') if failed else '',
            }
        )
    resources.note_workflow_run(trigger=usage.WORKFLOW_TRIGGERS_OR_TEST.get(trigger, 'other'), steps=walked)
    outcome = 'failed' if error else 'ok'
    if test:
        if trigger == 'test':
            usage.inc(ap, workspace, 'workflow.test', outcome=outcome)
        return
    usage.inc(ap, workspace, 'workflow.run', trigger=trigger, outcome=outcome)
    usage.inc(
        ap,
        workspace,
        'workflow.size',
        steps=usage.bucket(len(walked), (4, 11, 31, 101), ('<=3', '<=10', '<=30', '<=100', '>100')),
        dur=usage.bucket(seconds, *SECONDS),
    )
    for step in walked:
        usage.inc(ap, workspace, 'workflow.step', step=step['type'], outcome=step['outcome'])
        if step['detail']:
            usage.inc(
                ap,
                workspace,
                'workflow.step.detail',
                step=step['type'],
                detail=step['detail'],
                outcome=step['outcome'],
            )
        if step['err']:
            usage.inc(ap, workspace, 'workflow.step.error', step=step['type'], err=step['err'])


def _by(context) -> str:
    if usage.actor.get() == 'assistant':
        return 'assistant'
    kind = getattr(getattr(context, 'principal', None), 'principal_type', None)
    return {PrincipalType.ACCOUNT: 'webui', PrincipalType.API_KEY: 'api'}.get(kind, 'other')


@never_raises
def workflow_saved(ap, context, workspace, action, before, after) -> None:
    """A definition changed; ``before`` and ``after`` are graphs or None."""
    by = _by(context)
    usage.inc(ap, workspace, 'workflow.save', action=action, by=by)
    old, new = (Counter(step_type(node.get('type')) for node in _nodes(graph)) for graph in (before, after))
    for change, types in (('added', new - old), ('removed', old - new)):
        for kind, amount in types.items():
            usage.inc(ap, workspace, 'workflow.design', amount, step=kind, change=change, by=by)
