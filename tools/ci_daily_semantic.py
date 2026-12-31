"""Run two isolated pytest processes and reconcile their Daily semantic evidence."""

from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
import os
from pathlib import Path
from time import monotonic
from xml.etree import ElementTree as ET

import pytest

from tests.utils.required_suites import RequiredSuite
from tools.ci_core_shards import junit_id
from tools.verify_junit import verify_report


class Batch(RequiredSuite):
    def __init__(self, index):
        super().__init__('daily_semantic')
        self.index = index
        self.collected = []

    def pytest_collection_finish(self, session):
        # Check the complete contract set before assigning whole modules. The
        # inherited report and session hooks then require each assigned case.
        options = session.config.option
        if options.keyword or options.deselect or options.collectonly or options.markexpr != self.suite:
            raise pytest.UsageError('Daily batches require the complete semantic selection')
        super().pytest_collection_finish(session)
        self.collected = sorted(item.nodeid for item in session.items)
        files = sorted({item.nodeid.split('::')[0] for item in session.items})
        selected = set(files[self.index :: 2])
        keep, omit = [], []
        for item in session.items:
            (keep if item.nodeid.split('::')[0] in selected else omit).append(item)
        session.config.hook.pytest_deselected(items=omit)
        session.items[:] = keep
        self.items = {item.nodeid: self.items[item.nodeid] for item in keep}


def run_batch(index, folder, seed):
    start = monotonic()
    batch = Batch(index)
    report = folder / f'semantic-{index}.xml'
    report.unlink(missing_ok=True)
    code = pytest.main(
        [
            'tests/daily/semantic',
            '-m',
            batch.suite,
            f'--hypothesis-seed={seed}',
            '--hypothesis-show-statistics',
            '-q',
            '--tb=short',
            '-rs',
            '-p',
            'no:cacheprovider',
            f'--junitxml={report}',
        ],
        plugins=[batch],
    )
    return code, batch.collected, sorted(batch.passed), report, monotonic() - start


def combine(results, output):
    if len(results) != 2:
        raise ValueError('Both Daily batches must report')
    suites = ET.Element('testsuites')
    expected = results[0][1]
    observed = []
    for code, collected, passed, report, seconds in results:
        if code or not collected or collected != expected:
            raise ValueError(f'{report}: pytest failed ({code}) or inconsistent collection')
        verify_report(report)
        root = ET.parse(report)
        ids = [(t.attrib['classname'], t.attrib['name']) for t in root.findall('testsuite/testcase')]
        if Counter(ids) != Counter(map(junit_id, passed)):
            raise ValueError(f'{report}: JUnit does not match executed tests')
        observed.extend(passed)
        suites.extend(root.findall('testsuite'))
        print(f'{report.name}: {len(passed)} passed in {seconds:.1f}s')
    if len(set(expected)) != len(expected) or sorted(observed) != expected:
        raise ValueError('Missing or duplicate semantic cases')
    ET.ElementTree(suites).write(output, encoding='utf-8', xml_declaration=True)


def main():
    start = monotonic()
    folder = Path(os.environ['LANGBOT_GUIDANCE_DIR'])
    seed = os.environ['SEMANTIC_SEED']
    output = folder / 'semantic.xml'
    if any(folder.glob('*-guidance.json')):
        raise ValueError('Use a fresh directory for semantic guidance')
    output.unlink(missing_ok=True)
    with ProcessPoolExecutor(max_workers=2, mp_context=get_context('spawn')) as pool:
        jobs = [pool.submit(run_batch, index, folder, seed) for index in range(2)]
        results = [job.result() for job in jobs]
    combine(results, output)
    with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as stream:
        print(f'Semantic checks took {monotonic() - start:.1f}s on two processes.', file=stream)
        for _, _, passed, report, seconds in results:
            print(f'- {report.name} — {len(passed)} cases in {seconds:.1f}s', file=stream)


if __name__ == '__main__':
    main()
