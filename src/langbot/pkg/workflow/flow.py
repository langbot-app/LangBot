"""Walk one path of a validated workflow and collect its step records."""

import asyncio
from datetime import datetime, timezone

from .graph import CATALOG, reachable, render, settings_value, validate
from .steps import run_step
from .templates import single_reference


# Config whose lone references keep their type instead of becoming text.
NATIVE = {
    'condition': ('cases',),
    'transform': ('input', 'by', 'rows', 'fallback'),
    'set': ('items',),
    'remember': ('items',),
    'code': ('inputs',),
    'tool': ('params',),
    'operation': ('params',),
    'loop': ('items',),
    'table': ('values', 'filters'),
}
# These read or compute, so trying again cannot do anything twice.
RETRYABLE = {'llm', 'agent', 'classify', 'extract', 'knowledge', 'tts', 'asr', 'code', 'history', 'http', 'tool'}
NO_FALLBACK = {'start', 'condition', 'handoff'}
RUN_SECONDS = 600
# Every step a run takes, counting each pass through a loop.
MAX_STEPS = 1000
# Waiting for a person or a delay does not use up the time of the run.
WAITING = ('ask', 'delay', 'agent_receipt')


def failed_outputs(kind, config):
    """Outputs of a step that failed but lets the flow go on."""
    if kind == 'http':
        return {'status': 0, 'body': '', 'json': None}
    if kind in ('llm', 'agent', 'call'):
        return {'text': ''}
    return {key: None for key in CATALOG[kind]['outputs'] if key != 'error'}


# Read by programs, so yes and no stay true and false.
MACHINE = ('http', 'code', 'platform', 'condition', 'tool', 'operation')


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
    local_zone=None,
    start=None,
    words=None,
    sample=None,
    on_wait=None,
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
    results = {
        'trigger': message,
        'settings': {item['key']: settings_value(item) for item in graph.get('settings') or []},
    }
    # Loops being walked, innermost last: their step id, items, position, collected results and current step ids.
    loops = []
    checkpoint = getattr(runtime, 'checkpoint', None)
    if checkpoint and checkpoint.resuming:
        current = checkpoint.restore(results, memory, steps, loops)
    try:
        async with asyncio.timeout(RUN_SECONDS) as budget:
            while current is not None:
                if len(steps) >= MAX_STEPS:
                    return steps, f'Workflow ran more than {MAX_STEPS} steps'
                node = nodes[current]
                kind = node['type']
                if checkpoint:
                    await checkpoint.before(current, kind, steps, loops, results, memory)
                started = datetime.now(timezone.utc)
                # Live workflows may cross midnight or a clock change while waiting.
                # Keep the fixed time supplied by previews when no zone is passed.
                if local_zone is not None:
                    now = started.astimezone(local_zone)
                step = dict(
                    seq=len(steps) + 1,
                    node_id=current,
                    node_type=kind,
                    node_name=node.get('name') or current,
                    inputs={},
                    outputs={},
                    branch=None,
                    started_at=started.replace(tzinfo=None),
                    status='failed',
                    error=None,
                )
                steps.append(step)
                inputs = {}
                remaining = None
                try:
                    config = node['config']
                    if kind == 'start':
                        # Trigger settings are not run input and may hold a webhook secret.
                        inputs = {}
                    elif kind == 'dispatch_agent':
                        inputs = dict(config)
                        inputs['text'] = render(config.get('text', ''), results, memory, now)
                    elif kind == 'agent_receipt':
                        inputs = dict(config)
                    elif kind == 'convert':
                        inputs = render(
                            {key: value for key, value in config.items() if key != 'template'}, results, memory, now
                        )
                        inputs['template'] = config.get('template', '')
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
                    if kind in ('reply', 'send') and 'content' in inputs:
                        parts = []
                        for raw, part in zip(config['content'], inputs['content']):
                            ref = single_reference(raw.get('ref', '')) if raw['type'] == 'image' else None
                            source = ref.removesuffix('.image') if ref and ref.endswith('.image') else None
                            if nodes.get(source, {}).get('type') == 'convert' and source in results:
                                card = results[source]
                                if card.get('images'):
                                    parts.extend({'type': 'image', 'ref': page['image']} for page in card['images'])
                                    continue
                                if card.get('text'):
                                    parts.append({'type': 'text', 'text': card['text']})
                                    continue
                            parts.append(part)
                        inputs['content'] = parts
                    if kind in WAITING:
                        if on_wait is not None:
                            await on_wait()
                        remaining = budget.when() - asyncio.get_running_loop().time()
                        budget.reschedule(None)
                    retries = int(config.get('retry') or 0) if kind in RETRYABLE else 0
                    attempts = 1 + max(0, min(3, retries))
                    for attempt in range(attempts):
                        try:
                            answer = sample(node, inputs) if sample else None
                            if answer is not None:
                                outputs, branch = answer
                                break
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
                                step_id=current,
                            )
                        except Exception as exc:
                            if attempt + 1 == attempts:
                                raise
                            if kind == 'agent':
                                # Importing the Runner at module load would cycle through the Assistant service.
                                from ..agent.runner.errors import RunnerExecutionError

                                if isinstance(exc, RunnerExecutionError) and exc.error_code == 'cancelled':
                                    raise
                            await asyncio.sleep(attempt + 1)
                            continue
                        if not (kind == 'http' and outputs.get('error')) or attempt + 1 == attempts:
                            break
                        await asyncio.sleep(attempt + 1)
                except Exception as exc:
                    step['error'] = str(exc) or type(exc).__name__
                    failures = getattr(runtime, 'failures', None)
                    if failures is not None:
                        failures[step['seq']] = type(exc).__name__
                    if kind in NO_FALLBACK or node['config'].get('on_error') != 'continue':
                        return steps, f'{step["node_name"]}: {step["error"]}'
                    outputs = {**failed_outputs(kind, inputs), 'error': step['error']}
                    branch = 'else' if CATALOG[kind]['branches'] != 'none' else None
                finally:
                    if remaining is not None and not budget.expired():
                        budget.reschedule(asyncio.get_running_loop().time() + remaining)
                    step['finished_at'] = datetime.now(timezone.utc).replace(tzinfo=None)
                step.update(outputs=outputs, branch=branch)
                if kind in ('condition', 'http'):
                    step['error'] = outputs.get('error')
                if kind == 'http' and step['error'] and inputs.get('on_error') != 'continue':
                    return steps, f'{step["node_name"]}: {step["error"]}'
                step['status'] = 'failed' if kind != 'condition' and step['error'] else 'completed'
                results[current] = outputs
                # Nested steps also belong to the current item of every enclosing loop.
                for frame in loops:
                    frame['step_ids'].add(current)
                if kind == 'handoff':
                    break
                if kind == 'loop' and branch == 'each':
                    loops.append(
                        {'id': current, 'items': outputs['items'], 'index': 0, 'results': [], 'step_ids': set()}
                    )
                current = edges.get((current, branch))
                while current is None and loops:
                    # The path of one item ended: start the next item, or leave the loop.
                    frame = loops[-1]
                    frame['results'].append(outputs)
                    frame['index'] += 1
                    loop_outputs = {
                        **results[frame['id']],
                        'results': list(frame['results']),
                    }
                    if frame['index'] < len(frame['items']):
                        # Step outputs from the previous item are no longer visible.
                        # Collected loop results and explicit memory are separate.
                        for step_id in frame['step_ids']:
                            results.pop(step_id, None)
                        frame['step_ids'].clear()
                        loop_outputs.update(item=frame['items'][frame['index']], index=frame['index'])
                        current = edges.get((frame['id'], 'each'))
                    else:
                        loops.pop()
                        loop_outputs.update(item=None, index=None)
                        current = edges.get((frame['id'], 'else'))
                        outputs = loop_outputs
                    results[frame['id']] = loop_outputs
    except TimeoutError:
        if steps:
            steps[-1]['error'] = f'Workflow timed out after {RUN_SECONDS} seconds'
        return steps, f'Workflow timed out after {RUN_SECONDS} seconds'
    return steps, None
