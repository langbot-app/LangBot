"""Private pytest plugin for recording what a mutation subprocess actually executed."""

import hashlib
import json
import os
from pathlib import Path
import sys


_uncertain = set()
_executed = set()


def pytest_runtest_logreport(report):
    if report.when == 'call':
        _executed.add(report.nodeid)
    if report.skipped or hasattr(report, 'wasxfail') or (report.when != 'call' and report.failed):
        _uncertain.add(report.nodeid)


def pytest_sessionfinish(session):
    target = Path(os.environ['LANGBOT_MUTATION_TARGET'])
    modules = [
        name
        for name, module in tuple(sys.modules.items())
        if isinstance(path := getattr(module, '__file__', None), str)
        and path.endswith(target.name)
        and Path(path).resolve() == target
    ]
    Path(os.environ['LANGBOT_MUTATION_RECEIPT']).write_text(
        json.dumps(
            {
                'tests': [item.nodeid for item in session.items],
                'modules': modules,
                'executed': sorted(_executed),
                'incomplete': sorted(_uncertain),
                'source': str(target),
                'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            },
            indent=2,
        ),
        encoding='utf-8',
    )
