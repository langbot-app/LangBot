"""Budgeted exploration of model import transitions after the ordinary state machine."""

from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import NamedTuple

from hypothesis.statistics import collector


class Step(NamedTuple):
    action: str
    slot: int | None = None


@dataclass(frozen=True)
class State:
    live: frozenset[int] = frozenset()
    pending: Step | None = None
    previous: str = 'start'

    def enabled(self, size):
        if self.previous not in ('start', 'restart'):
            yield Step('restart')
        if self.live:
            yield Step('change endpoint', min(self.live))
        if self.pending:
            yield Step('retry', self.pending.slot)
        for key in range(size):
            for action in ('edit', 'delete') if key in self.live else ('create',):
                yield Step(action, key)
                yield Step('rollback ' + action, key)

    def advance(self, step):
        live, pending = self.live, self.pending
        action, key = step
        if action.startswith('rollback '):
            pending = Step(action.removeprefix('rollback '), key)
        elif action not in ('restart', 'change endpoint'):
            change = pending if action == 'retry' else step
            live = live - {key} if change.action == 'delete' else live | {key}
            if pending and pending.slot == key:
                pending = None
        return State(live, pending, action)


def witnesses(size, depth):
    """One shortest feasible history per adjacent pair. Values never affect eligibility."""
    paths = {}
    queue = deque([(State(), ())])
    seen = {State()}
    while queue:
        state, prefix = queue.popleft()
        if len(prefix) == depth:
            continue
        for step in state.enabled(size):
            path = (*prefix, step)
            paths.setdefault(f'{state.previous} -> {step.action}', path)
            after = state.advance(step)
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
        if not any(e.startswith('start -> ') for e in edges):
            raise AssertionError('Missing initial transition in a generated history')
        counts.update(edges)
    return counts


def plan(paths, counts, budget):
    """Always retest #4193. Spend the extra budget on histories covering the most gaps."""
    if budget < 1:
        raise ValueError('Reserve at least one history for #4193')
    if unknown := counts.keys() - paths.keys():
        raise AssertionError(f'Unknown transitions: {sorted(unknown)}')
    selected = [paths['start -> rollback create']]
    missing = paths.keys() - counts.keys() - set(pairs(selected[0]))

    def priority(edge):
        path = paths[edge]
        return (-len(missing.intersection(pairs(path))), len(path), edge)

    while missing and len(selected) < budget:
        path = paths[min(missing, key=priority)]
        selected.append(path)
        missing.difference_update(pairs(path))
    return selected


def guide(run, replay: Callable, *, size, depth, examples, budget=32):
    counts = observe(run, examples)
    paths = witnesses(size, depth)
    selected = plan(paths, counts, budget)
    destination = os.getenv('LANGBOT_CATALOG_GUIDANCE')
    report = {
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
