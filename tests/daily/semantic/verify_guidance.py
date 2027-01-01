"""Check every Daily exploration report before publishing the job summary."""

import json
import os
from pathlib import Path

from tests.daily.semantic.guidance import pairs


# History depth and supplemental budget are independent of the 40 ordinary draws.
REQUIRED = {
    'delegation': (8, 24),
    'skills': (8, 24),
    'index': (8, 24),
    'cutover': (8, 24),
    'catalog': (10, 32),
    'shared': (8, 24),
    'feedback': (8, 24),
    'tasks': (8, 24),
    'schedule': (8, 24),
    'sessions': (8, 24),
    'retry': (8, 24),
    'resume': (8, 24),
    'routing': (8, 24),
}


def summary(report, name, seed, commit):
    depth, budget = REQUIRED[name]
    expected = {
        'machine': name,
        'seed': seed,
        'commit': commit,
        'status': 'passed',
        'random_histories': 40,
        'depth': depth,
        'budget': budget,
    }
    for key, value in expected.items():
        if report[key] != value:
            raise ValueError(f'{name}: expected {key}={value!r}, got {report[key]!r}')
    hits = report['random_hits']
    if (
        len(hits) != report['random_covered']
        or any(type(count) is not int or not 1 <= count <= 40 for count in hits.values())
        or sum(count for edge, count in hits.items() if edge.startswith('start -> ')) != 40
    ):
        raise ValueError(f'{name}: invalid random counts')
    plan = report['plan']
    if not (0 < len(plan) == report['completed'] <= budget):
        raise ValueError(f'{name}: incomplete replay')
    covered = set(hits)
    for path in plan:
        if not 0 < len(path) <= depth:
            raise ValueError(f'{name}: invalid path length')
        covered.update(pairs(path))
    remaining = set(report['remaining'])
    if (
        len(covered) != report['covered']
        or len(remaining) != len(report['remaining'])
        or covered & remaining
        or len(covered | remaining) != report['reachable']
    ):
        raise ValueError(f'{name}: inconsistent transition counts')
    return (
        f'{name.title()} transitions: {len(hits)} after 40 random histories, '
        f'{len(covered)}/{report["reachable"]} after {len(plan)} extra histories. '
        f'{len(remaining)} remaining.'
    )


def verify(directory, seed, commit):
    for name in REQUIRED:
        report = json.loads((directory / f'{name}-guidance.json').read_text(encoding='utf-8'))
        print(summary(report, name, seed, commit))


if __name__ == '__main__':
    verify(Path(os.environ['LANGBOT_GUIDANCE_DIR']), os.environ['SEMANTIC_SEED'], os.environ['GITHUB_SHA'])
