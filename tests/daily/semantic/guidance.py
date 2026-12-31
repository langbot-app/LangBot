"""Budgeted exploration of adjacent actions after each ordinary state machine."""

from collections import Counter, deque
from collections.abc import Callable
from functools import wraps
import json
import os
from pathlib import Path
from typing import NamedTuple

from hypothesis.statistics import collector


class Step(NamedTuple):
    action: str
    slot: int | None = None


def witnesses(size, depth, *, initial):
    """One shortest feasible history per adjacent pair. Values never affect eligibility."""
    paths = {}
    queue = deque([(initial, ())])
    seen = {initial}
    while queue:
        state, prefix = queue.popleft()
        if len(prefix) == depth:
            continue
        for step in state.enabled(size):
            path = (*prefix, step)
            paths.setdefault(f'{state.previous} -> {step.action}', path)
            after = state.advance(step)
            if after.previous != step.action:
                raise AssertionError(f'Incorrect previous action after {step}')
            if after not in seen:
                seen.add(after)
                queue.append((after, path))
    return paths


def pairs(path):
    previous = 'start'
    for action, _ in path:
        yield f'{previous} -> {action}'
        previous = action


def observe(run, expected):
    """Read the locked Hypothesis statistics once, forwarding them to pytest unchanged."""
    reports = []
    upstream = collector.value

    def capture(report):
        reports.append(report)
        if upstream is not None:
            upstream(report)

    with collector.with_value(capture):
        run()
    # Invalid draws, explicit examples and shrinking cannot close a coverage gap.
    [stats] = reports
    valid = [c for c in stats['generate-phase']['test-cases'] if c['status'] == 'valid']
    if len(valid) != expected:
        raise AssertionError(f'Expected {expected} generated histories, got {len(valid)}')
    counts = Counter()
    for case in valid:
        edges = {e for e in case['events'] if ' -> ' in e}
        if sum(e.startswith('start -> ') for e in edges) != 1:
            raise AssertionError('Expected one initial transition in a generated history')
        counts.update(edges)
    return counts


def plan(paths, counts, budget, *, initial, size, depth, regression):
    """Reserve one history for a known regression. Spend the extra budget on histories covering the most gaps."""
    if budget < 1:
        raise ValueError('Reserve at least one history for a regression')
    if unknown := counts.keys() - paths.keys():
        raise AssertionError(f'Unknown transitions: {sorted(unknown)}')
    selected = [regression]
    missing = paths.keys() - counts.keys() - set(pairs(selected[0]))

    def priority(edge):
        path = paths[edge]
        return (-len(missing.intersection(pairs(path))), len(path), edge)

    while missing and len(selected) < budget:
        path = paths[min(missing, key=priority)]
        missing.difference_update(pairs(path))
        # Continue on the same database while a legal next step closes another gap.
        state = initial
        for step in path:
            state = state.advance(step)
        while len(path) < depth:
            for step in state.enabled(size):
                edge = f'{state.previous} -> {step.action}'
                if edge in missing:
                    missing.remove(edge)
                    path = (*path, step)
                    state = state.advance(step)
                    break
            else:
                break
        selected.append(path)
    return selected


def guided(name, *, initial, replay, regression, size=1, budget=24):
    """Keep Hypothesis in charge of producing and shrinking the original histories."""

    def decorate(case):
        run = case.runTest

        @wraps(run)
        def run_with_guidance(self):
            guide(
                lambda: run(self),
                replay,
                name=name,
                initial=initial,
                regression=regression,
                size=size,
                depth=self.settings.stateful_step_count,
                examples=self.settings.max_examples,
                budget=budget,
            )

        case.runTest = run_with_guidance
        return case

    return decorate


def guide(
    run,
    replay: Callable,
    *,
    size,
    depth,
    examples,
    budget,
    name,
    initial,
    regression,
):
    counts = observe(run, examples)
    if not 0 < len(regression) <= depth:
        raise ValueError('Regression outside the history length limit')
    state = initial
    for step in regression:
        if step not in state.enabled(size):
            raise ValueError(f'Unreachable regression step: {step}')
        state = state.advance(step)
    paths = witnesses(size, depth, initial=initial)
    selected = plan(paths, counts, budget, initial=initial, size=size, depth=depth, regression=regression)
    directory = os.getenv('LANGBOT_GUIDANCE_DIR')
    destination = Path(directory) / f'{name}-guidance.json' if directory else None
    if name == 'catalog' and not destination:
        destination = os.getenv('LANGBOT_CATALOG_GUIDANCE')
    report = {
        'machine': name,
        'depth': depth,
        'seed': os.getenv('SEMANTIC_SEED'),
        'commit': os.getenv('GITHUB_SHA'),
        'random_histories': examples,
        'random_hits': dict(sorted(counts.items())),
        'random_covered': len(counts),
        'reachable': len(paths),
        'budget': budget,
        'plan': selected,
        'completed': 0,
    }
    missing = paths.keys() - counts.keys()

    def save(status):
        if destination:
            report.update(status=status, covered=len(paths) - len(missing), remaining=sorted(missing))
            path = Path(destination)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
            temporary.replace(path)

    save('running')
    for index, path in enumerate(selected):
        try:
            actual = list(replay(path))
            assert actual == list(pairs(path))
        except BaseException as exc:
            save('failed')
            exc.add_note(f'Guided history {index}: {path}')
            raise
        missing.difference_update(actual)
        report['completed'] += 1
        save('running')
    save('passed')
