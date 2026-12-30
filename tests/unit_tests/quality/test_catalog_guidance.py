"""Coverage of valid histories can add work but must never reduce the random budget."""

import json

from hypothesis.statistics import collector
import pytest

from tests.daily.semantic.catalog_guidance import State, Step, guide, observe, pairs, plan, witnesses


def _stats(n=40):
    good = {'status': 'valid', 'events': ['start -> create', 'start -> create', 'unrelated event']}
    bad = {'status': 'invalid', 'events': ['create -> retry']}
    return {
        'generate-phase': {'test-cases': [good] * n + [bad, dict(bad, status='overrun')]},
        'shrink-phase': {'test-cases': [dict(bad, status='valid')]},
    }


def test_only_valid_random_histories_count_once_and_pytest_still_receives_statistics():
    reports = []
    with collector.with_value(reports.append):
        counts = observe(lambda: collector.value(_stats()), 40)
        assert counts == {'start -> create': 40}
        assert reports == [_stats()]
        with pytest.raises(AssertionError, match='Expected 40'):
            observe(lambda: collector.value(_stats(39)), 40)
        assert collector.value == reports.append


def test_shortest_witnesses_use_only_feasible_operations():
    paths = witnesses(3, 10)
    assert len(paths) == 81
    assert 'retry -> retry' not in paths and 'restart -> restart' not in paths
    assert 'delete -> retry' not in witnesses(3, 3)
    assert len(paths['delete -> retry']) == 4
    for target, path in paths.items():
        live = set()
        retry = None
        for action, key in path:
            if action == 'restart':
                continue
            if action == 'change endpoint':
                assert key in live
                continue
            if action == 'retry':
                assert retry and retry.slot == key
                action = retry.action
            operation = action.removeprefix('rollback ')
            assert (key in live) == (operation != 'create')
            if operation != action:
                retry = Step(operation, key)
            else:
                if retry and retry.slot == key:
                    retry = None
                if action == 'delete':
                    live.remove(key)
                else:
                    live.add(key)
        assert list(pairs(path))[-1] == target


def test_retries_follow_only_the_last_uncommitted_change():
    state = State().advance(Step('rollback create', 0)).advance(Step('create', 1))
    assert Step('retry', 0) in state.enabled(3)
    assert state.advance(Step('create', 0)).pending is None
    assert state.advance(Step('rollback edit', 1)).pending == Step('edit', 1)
    assert state.advance(Step('restart')).advance(Step('retry', 0)).live == {0, 1}


def test_history_is_mandatory_and_supplements_are_bounded_and_deterministic():
    paths = witnesses(3, 10)
    rollback = (Step('rollback create', 0),)
    full = dict.fromkeys(paths, 1)
    assert plan(paths, full, 32) == [rollback]
    with pytest.raises(AssertionError, match='Unknown'):
        plan(paths, {'retry -> retry': 1}, 32)
    with pytest.raises(ValueError):
        plan(paths, full, 0)
    for edge in ('edit -> retry', 'delete -> rollback edit', 'delete -> retry'):
        del full[edge]
    selected = plan(paths, full, 4)
    assert selected[0] == rollback
    assert selected == plan(dict(reversed(list(paths.items()))), full, 4)
    assert set(full).union(*(pairs(path) for path in selected)) == paths.keys()
    assert len(plan(paths, {}, 3)) == 3


def test_prior_random_failure_is_not_masked_or_replayed():
    def fail():
        raise RuntimeError('base failure')

    with pytest.raises(RuntimeError, match='base failure'):
        guide(fail, lambda _: pytest.fail('unexpected replay'), size=3, depth=10, examples=40)


@pytest.mark.parametrize('fault', [None, 'wrong transition', 'dispatch failed'])
def test_artifact_records_the_frozen_plan_and_only_credits_completed_histories(tmp_path, monkeypatch, fault):
    output = tmp_path / 'catalog.json'
    monkeypatch.setenv('LANGBOT_CATALOG_GUIDANCE', str(output))
    monkeypatch.setenv('SEMANTIC_SEED', '42')
    monkeypatch.setenv('GITHUB_SHA', 'candidate')
    plans = []

    def replay(path):
        snapshot = json.loads(output.read_text())
        assert snapshot['status'] == 'running'
        assert snapshot['completed'] == len(plans)
        plans.append(snapshot['plan'])
        if len(plans) == 2 and fault:
            if fault == 'dispatch failed':
                pytest.fail(fault)
            return []
        return list(pairs(path))

    def run():
        guide(lambda: collector.value(_stats()), replay, size=3, depth=10, examples=40, budget=3)

    if fault:
        with pytest.raises(pytest.fail.Exception if fault == 'dispatch failed' else AssertionError):
            run()
    else:
        run()
    result = json.loads(output.read_text())
    assert all(plan == result['plan'] for plan in plans)
    assert (result['seed'], result['commit']) == ('42', 'candidate')
    assert len(result['plan']) == result['budget'] == 3
    assert result['random_histories'] == 40 and result['random_covered'] == 1
    assert result['covered'] + len(result['remaining']) == result['reachable'] == 81
    if fault:
        assert (result['status'], result['completed'], result['covered']) == ('failed', 1, 2)
    else:
        assert (result['status'], result['completed']) == ('passed', 3)
        assert result['covered'] > 2
