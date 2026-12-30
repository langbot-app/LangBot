"""Run targeted regressions against pristine, deliberately broken and restored copies."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[2]
# Each selector exercises two modes. Stale anchors or missing tests must fail the gate.
MUTATIONS = {
    'delivery': (
        'plugins/Runner/LocalAgent',
        'components/runner/default.py',
        'if await interrupt_checker.is_cancelled(force=True):',
        'if await interrupt_checker.is_cancelled(force=False):',
        'tests/test_behavior_replay.py',
        'cancel_at_delivery',
    ),
    'steering': (
        'plugins/Runner/LocalAgent',
        'pkg/agent_core/loop.py',
        'if (not tool_iterations or self._follow_up) and is_empty_model_turn(turn):',
        'if not tool_iterations and is_empty_model_turn(turn):',
        'tests/test_behavior_replay.py',
        'empty_follow_up',
    ),
    'duplicate': (
        'sdk',
        'src/langbot_plugin/runtime/io/handler.py',
        'if previous is not None and not previous.done():',
        'if False:',
        'tests/runtime/io/test_rpc_delivery.py',
        'test_duplicate_inflight_request_and_reordered_replies',
    ),
}


def run(name):
    package, source, anchor, fault, test, selector = MUTATIONS[name]
    with tempfile.TemporaryDirectory(prefix='agent-mutation-') as tmp:
        root = Path(tmp) / 'copy'
        shutil.copytree(
            ROOT / package,
            root,
            ignore=shutil.ignore_patterns(
                '.venv', '__pycache__', '.git', '.pytest_cache', '.ruff_cache', 'build', 'dist', '*.egg-info'
            ),
        )
        path = root / source
        original = path.read_text(encoding='utf-8')
        if original.count(anchor) != 1:
            raise RuntimeError(f'{name}: update mutation for {source}, expected one anchor')
        # Prefer the isolated source to any editable install. Never reuse compiled bytecode.
        env = dict(os.environ, PYTHONPATH=str(root / 'src' if package == 'sdk' else root), PYTHONDONTWRITEBYTECODE='1')
        for stage in ('baseline', 'mutant', 'restored'):
            mutated = stage == 'mutant'
            path.write_text(original.replace(anchor, fault) if mutated else original, encoding='utf-8')
            report = Path(tmp) / f'{stage}.xml'
            result = subprocess.run(
                [sys.executable, '-m', 'pytest', '-q', test, '-k', selector, '--tb=short', f'--junitxml={report}'],
                env=env,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=90,
            )
            cases = ET.parse(report).findall('.//testcase') if report.is_file() else []
            failures = [item.find('failure') for item in cases if item.find('failure') is not None]
            valid = (
                result.returncode == int(mutated)
                and len(cases) == 2
                and all(
                    selector in x.get('name', '') and x.find('skipped') is None and x.find('error') is None
                    for x in cases
                )
                and len(failures) == (2 if mutated else 0)
                and all('assert ' in (f.get('message') or '') or 'AssertionError' in (f.text or '') for f in failures)
            )
            if not valid:
                print(result.stdout, result.stderr)
                raise RuntimeError(f'{name}/{stage} did not give the expected test verdict')
            print(f'{name}/{stage}: {len(cases)} cases, {len(failures)} expected assertion failures')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mutations', nargs='+', choices=MUTATIONS)
    for selected in parser.parse_args().mutations:
        run(selected)
