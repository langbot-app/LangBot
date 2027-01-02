"""Split full Core PR runs by module and reconcile the exact collected test IDs."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from xml.etree import ElementTree as ET

from tools.ci_core_tests import FULL


SHARDS = ('api', 'runner', 'rest')
TOMBSTONE = 'tests/integration/plugin/test_tombstone.py'


def shard_for(nodeid: str) -> str:
    if nodeid.startswith(('tests/unit_tests/api/', 'tests/unit_tests/box/')):
        return 'api'
    if nodeid.startswith(('tests/unit_tests/agent/', 'tests/unit_tests/schedule/')):
        return 'runner'
    # Include smoke, tombstone and any newly added paths by default.
    return 'rest'


def run_shard(name: str, output: Path) -> int:
    import pytest

    collected = []
    finished = []

    class Partition:
        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, config, items):
            # Apply the ordinary marker selection first. Never split a file's fixtures.
            collected.extend(sorted(item.nodeid for item in items))
            chosen, remaining = [], []
            for item in items:
                (chosen if shard_for(item.nodeid) == name else remaining).append(item)
            config.hook.pytest_deselected(items=remaining)
            items[:] = chosen

        def pytest_runtest_logfinish(self, nodeid):
            finished.append(nodeid)

    folder = output / f'core-shard-{name}'
    folder.mkdir(parents=True, exist_ok=True)
    os.environ['COVERAGE_FILE'] = str((folder / 'raw.coverage').resolve())
    result = pytest.main(
        [
            *FULL[0],
            TOMBSTONE,
            '-m',
            'not security',
            '--cov=langbot',
            '--cov-branch',
            '--cov-report=',
            '--cov-fail-under=0',
            '-q',
            '--tb=short',
            '-rs',
            f'--junitxml={folder / "results.xml"}',
        ],
        plugins=[Partition()],
    )
    (folder / 'cases.json').write_text(json.dumps({'collected': collected, 'finished': finished}), encoding='utf-8')
    return result


def junit_id(nodeid: str) -> tuple[str, str]:
    # Pytest only converts the path and class to dots, never the parameter ID.
    address, bracket, params = nodeid.partition('[')
    parts = address.split('::')
    parts[0] = parts[0].removesuffix('.py').replace('/', '.')
    return '.'.join(parts[:-1]), parts[-1] + bracket + params


def verify_results(folder: Path) -> ET.Element:
    suites = ET.Element('testsuites')
    expected = None
    observed = []
    for name in SHARDS:
        part = folder / f'core-shard-{name}'
        cases = json.loads((part / 'cases.json').read_text(encoding='utf-8'))
        if expected is None:
            expected = cases['collected']
        if not expected or cases['collected'] != expected:
            raise ValueError(f'{name}: missing or inconsistent collection')
        finished = cases['finished']
        if not finished or any(shard_for(nodeid) != name for nodeid in finished):
            raise ValueError(f'{name}: empty or misplaced tests')
        observed.extend(finished)
        report = ET.parse(part / 'results.xml')
        tests = report.findall('testsuite/testcase')
        reported = Counter((t.attrib['classname'], t.attrib['name']) for t in tests)
        if reported != Counter(map(junit_id, finished)) or any(
            t.find('failure') is not None or t.find('error') is not None for t in tests
        ):
            raise ValueError(f'{name}: incomplete or failed JUnit report')
        suites.extend(report.findall('testsuite'))
    if len(set(expected)) != len(expected) or Counter(observed) != Counter(expected):
        raise ValueError('Missing or duplicate test IDs across Core shards')
    print(f'Verified all {len(observed)} Core tests exactly once.')
    return suites


def combine(folder: Path) -> None:
    import coverage

    suites = verify_results(folder)
    files = []
    for name in SHARDS:
        path = folder / f'core-shard-{name}' / 'raw.coverage'
        raw = coverage.CoverageData(basename=str(path))
        raw.read()
        if not raw.has_arcs() or not any(raw.arcs(file) for file in raw.measured_files()):
            raise ValueError(f'{name}: missing branch coverage')
        files.append(str(path))
    ET.ElementTree(suites).write('core-unit-results.xml', encoding='utf-8', xml_declaration=True)
    cov = coverage.Coverage(branch=True, source=['langbot'])
    # Independent workers can have different absolute checkout paths.
    source = Path('src/langbot').resolve()
    cov.set_option('paths', {'source': [str(source), '*/src/langbot']})
    cov.combine(data_paths=files, strict=True, keep=True)
    # Import discovery tests extend langbot.__path__ with temporary packages.
    # Only production files exist on the reporting worker. Never ignore missing
    # production sources or silently lose data from an unmapped checkout.
    for file in cov.get_data().measured_files():
        if '/src/langbot/' in file and not Path(file).is_relative_to(source):
            raise ValueError(f'Unmapped Core source: {file}')
    cov.save()
    cov.xml_report(outfile='coverage.xml', include=[str(source / '*')])
    cov.json_report(outfile='coverage.json', include=[str(source / '*')])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=(*SHARDS, 'combine'))
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    if args.command == 'combine':
        combine(args.directory)
    else:
        return run_shard(args.command, args.directory)


if __name__ == '__main__':
    raise SystemExit(main())
