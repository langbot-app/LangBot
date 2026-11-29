"""Walk one path of a validated workflow and collect its step records."""

import asyncio
from datetime import datetime

from .graph import reachable, render, validate
from .steps import run_step


# Config whose lone references keep their type instead of becoming text.
NATIVE = {
    'condition': ('cases',),
    'transform': ('input', 'by', 'rows', 'fallback'),
    'set': ('items',),
    'remember': ('items',),
    'code': ('inputs',),
}
# Read by programs, so yes and no stay true and false.
MACHINE = ('http', 'code', 'platform', 'condition')


def blocking_issue(graph, issues, start=None):
    """The first error on the path of ``start``; problems in other flows do not block it."""
    errors = [issue for issue in issues if issue['severity'] == 'error']
    if start is not None and not any('node_id' not in issue for issue in errors):
        path = reachable(graph, [start])
        errors = [issue for issue in errors if issue['node_id'] in path]
    if not errors:
        return None
    return ': '.join(str(errors[0][key]) for key in ('node_id', 'field', 'code') if errors[0].get(key))


async def execute_flow(
    graph,
    message,
    *,
    ap,
    runtime,
    memory,
    save_memory,
    history,
    models,
    targets,
    issues=None,
    now=None,
    start=None,
    words=None,
):
    if issues is None:
        issues = validate(graph, models=models, targets=targets)
    steps = []
    rejected = blocking_issue(graph, issues, start)
    if rejected:
        return steps, rejected

    nodes = {node['id']: node for node in graph['nodes']}
    edges = {(edge['from'], edge.get('branch')): edge['to'] for edge in graph['edges']}
    current = start or next(node['id'] for node in nodes.values() if node['type'] == 'start')
    # Steps shared by several flows read the start that fired as `trigger`.
    results = {'trigger': message}
    try:
        async with asyncio.timeout(300):
            while current is not None:
                node = nodes[current]
                kind = node['type']
                step = dict(
                    seq=len(steps) + 1,
                    node_id=current,
                    node_type=kind,
                    node_name=node.get('name') or current,
                    inputs={},
                    outputs={},
                    branch=None,
                    started_at=datetime.now(),
                    status='failed',
                    error=None,
                )
                steps.append(step)
                inputs = {}
                try:
                    config = node['config']
                    if kind == 'start':
                        # Trigger settings are not run input and may hold a webhook secret.
                        inputs = {}
                    elif kind == 'code':
                        inputs = {
                            **render(
                                {key: value for key, value in config.items() if key != 'code'},
                                results,
                                memory,
                                now,
                                native=NATIVE['code'],
                            ),
                            'code': config['code'],
                        }
                    else:
                        inputs = render(
                            config,
                            results,
                            memory,
                            now,
                            native=NATIVE.get(kind, ()),
                            words=None if kind in MACHINE else words,
                            as_json=kind == 'http',
                        )
                    step['inputs'] = inputs
                    outputs, branch = await run_step(
                        kind,
                        inputs,
                        message,
                        ap=ap,
                        runtime=runtime,
                        memory=memory,
                        save_memory=save_memory,
                        history=history,
                        now=now,
                        words=words,
                    )
                except Exception as exc:
                    step['error'] = str(exc) or type(exc).__name__
                    if kind not in ('llm', 'http', 'platform') or inputs.get('on_error') != 'continue':
                        return steps, f'{step["node_name"]}: {step["error"]}'
                    outputs = {
                        'llm': {'text': ''},
                        'http': {'status': 0, 'body': '', 'json': None},
                        'platform': {'result': None},
                    }[kind]
                    outputs['error'] = step['error']
                    branch = None
                finally:
                    step['finished_at'] = datetime.now()
                step.update(outputs=outputs, branch=branch)
                if kind in ('condition', 'http'):
                    step['error'] = outputs.get('error')
                if kind == 'http' and step['error'] and inputs.get('on_error') != 'continue':
                    return steps, f'{step["node_name"]}: {step["error"]}'
                step['status'] = 'failed' if kind != 'condition' and step['error'] else 'completed'
                results[current] = outputs
                current = edges.get((current, branch))
    except TimeoutError:
        if steps:
            steps[-1]['error'] = 'Workflow timed out after 300 seconds'
        return steps, 'Workflow timed out after 300 seconds'
    return steps, None
