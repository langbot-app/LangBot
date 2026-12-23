"""Partition the original startup selection and check all shard receipts together."""

from collections import Counter
import json
import os
from pathlib import Path
import sys
from xml.etree import ElementTree as ET

from tools.ci_core_shards import junit_id
from tools.verify_junit import verify_report


BROWSER_MODULE = 'tests/e2e/test_runner_plugin_runtime.py::'
BROWSER_CASE = BROWSER_MODULE + 'test_chromium_pipeline_save_copy_execute_real_runtime'
STARTUP_CASES = {
    'tests/e2e/test_startup.py::TestStartupFlow::test_process_is_running',
    'tests/e2e/test_runtime_outage.py::test_builtin_commands_across_runtime_outage',
}
RECEIVER = 'tests/e2e/test_message_policy_telemetry.py::'
# Only these independent, real-clock scenarios may be deferred. New tests
# remain in the normal PR selection until they are explicitly classified.
RECEIVER_CASES = {
    RECEIVER + 'test_command_telemetry_at_local_receiver[True]': 'telemetry',
    RECEIVER + 'test_command_telemetry_at_local_receiver[False]': 'telemetry',
    RECEIVER + 'test_heartbeat_refreshes_live_resources_at_local_receiver': 'telemetry',
    RECEIVER + 'test_builtin_permissions_at_local_receiver': 'permissions',
    RECEIVER + 'test_plugin_permissions_at_local_receiver': 'permissions',
}


def focused_targets(lanes: list[str]) -> list[str]:
    targets = [BROWSER_CASE] if 'browser' in lanes else []
    if 'telemetry' in lanes:
        targets.append(RECEIVER.removesuffix('::'))
    return targets


def lane_for(nodeid: str, *, focused: bool = False) -> str:
    # The browser test shares module-scoped Core, Runtime and plugin fixtures.
    if nodeid.startswith(BROWSER_MODULE):
        return 'browser'
    # A focused receiver check must keep the whole file, including new tests.
    return RECEIVER_CASES.get(nodeid, 'telemetry' if focused else 'startup')


def run_lane(lane: str, args: list[str]) -> int:
    import pytest

    focused = args[0] == '--focused'
    if focused:
        args = [*focused_targets(json.loads(os.environ['STARTUP_LANES'])), *args[1:]]

    class Partition:
        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, config, items):
            # Collect after the original marker, name and file exclusions.
            ids = sorted(item.nodeid for item in items)
            Path('startup-collection.json').write_text(json.dumps(ids), encoding='utf-8')
            chosen, remaining = [], []
            for item in items:
                (chosen if lane_for(item.nodeid, focused=focused) == lane else remaining).append(item)
            config.hook.pytest_deselected(items=remaining)
            items[:] = chosen

    return pytest.main(args, plugins=[Partition()])


def verify(folder: Path, lanes: list[str], *, is_pr: bool) -> None:
    allowed = [['browser', 'startup', 'telemetry', 'permissions']]
    if is_pr:
        allowed.extend(
            [['browser', 'startup'], ['browser'], ['telemetry', 'permissions'], ['browser', 'telemetry', 'permissions']]
        )
    if lanes not in allowed:
        raise ValueError(f'Unexpected startup matrix: {lanes}')
    focused = 'startup' not in lanes
    required = set() if focused else STARTUP_CASES.copy()
    if 'browser' in lanes:
        required.add(BROWSER_CASE)
    if not focused or 'telemetry' in lanes:
        required.update(RECEIVER_CASES)
    actual_parts = {part.name for part in folder.glob('e2e-startup-results-*')}
    if actual_parts != {f'e2e-startup-results-{lane}' for lane in lanes}:
        raise ValueError(f'Startup artifacts do not match selected lanes: {actual_parts}')
    expected = None
    total = 0
    for lane in lanes:
        part = folder / f'e2e-startup-results-{lane}'
        ids = json.loads((part / 'startup-collection.json').read_text(encoding='utf-8'))
        if expected is None:
            expected = ids
            missing = required - set(ids)
            if len(ids) != len(set(ids)) or missing:
                raise ValueError(f'Duplicate startup ID or missing required cases: {missing}')
        if ids != expected:
            raise ValueError(f'{lane}: startup collections differ')
        report = part / 'e2e-results.xml'
        count = verify_report(report)
        actual = Counter((t.attrib['classname'], t.attrib['name']) for t in ET.parse(report).iter('testcase'))
        wanted = Counter(junit_id(nodeid) for nodeid in ids if lane_for(nodeid, focused=focused) == lane)
        if actual != wanted:
            raise ValueError(f'{lane}: missing {wanted - actual}, unexpected {actual - wanted}')
        total += count
        print(f'{lane}: {count} passed')
    deferred = [nodeid for nodeid in expected if lane_for(nodeid, focused=focused) not in lanes]
    if deferred and (focused or set(deferred) != RECEIVER_CASES.keys()):
        raise ValueError(f'Unexpectedly deferred startup cases: {deferred}')
    print(f'Verified {total} startup tests. Deferred to Daily: {deferred}')


if __name__ == '__main__':
    if sys.argv[1] == 'verify':
        verify(
            Path('.qa/startup'),
            json.loads(os.environ['STARTUP_LANES']),
            is_pr=os.environ.get('GITHUB_EVENT_NAME') == 'pull_request',
        )
    else:
        raise SystemExit(run_lane(sys.argv[1], sys.argv[2:]))
