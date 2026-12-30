"""Coverage of valid histories can add work but must never reduce the random budget."""

import json

from hypothesis.statistics import collector
import pytest

from tests.daily.semantic.guidance import Step, guide, observe, pairs, plan, witnesses
from tests.daily.semantic.test_catalog_sequences import CatalogState
from tests.daily.semantic.verify_guidance import REQUIRED, summary, verify

ROLLBACK = (Step('rollback create', 0),)
PLANNER = dict(initial=CatalogState(), size=3, depth=10, regression=ROLLBACK)
CATALOG = dict(name='catalog', examples=40, **PLANNER)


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
    paths = witnesses(3, 10, initial=CatalogState())
    assert len(paths) == 81
    assert 'retry -> retry' not in paths and 'restart -> restart' not in paths
    assert 'delete -> retry' not in witnesses(3, 3, initial=CatalogState())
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
    state = CatalogState().advance(Step('rollback create', 0)).advance(Step('create', 1))
    assert Step('retry', 0) in state.enabled(3)
    assert state.advance(Step('create', 0)).pending is None
    assert state.advance(Step('rollback edit', 1)).pending == Step('edit', 1)
    assert state.advance(Step('restart')).advance(Step('retry', 0)).live == {0, 1}


def test_history_is_mandatory_and_supplements_are_bounded_and_deterministic():
    paths = witnesses(3, 10, initial=CatalogState())
    rollback = (Step('rollback create', 0),)
    full = dict.fromkeys(paths, 1)
    assert plan(paths, full, 32, **PLANNER) == [rollback]
    with pytest.raises(AssertionError, match='Unknown'):
        plan(paths, {'retry -> retry': 1}, 32, **PLANNER)
    with pytest.raises(ValueError):
        plan(paths, full, 0, **PLANNER)
    for edge in ('edit -> retry', 'delete -> rollback edit', 'delete -> retry'):
        del full[edge]
    selected = plan(paths, full, 4, **PLANNER)
    assert selected[0] == rollback
    assert selected == plan(dict(reversed(list(paths.items()))), full, 4, **PLANNER)
    assert set(full).union(*(pairs(path) for path in selected)) == paths.keys()
    assert len(plan(paths, {}, 3, **PLANNER)) == 3


def test_one_supplement_can_cover_a_chain_without_restarting_from_the_initial_state():
    paths = witnesses(3, 10, initial=CatalogState())
    gaps = {'create -> edit', 'edit -> delete', 'delete -> restart'}
    hits = dict.fromkeys(paths.keys() - gaps, 1)
    fixed, path = plan(paths, hits, 2, **PLANNER)
    assert fixed == ROLLBACK
    assert gaps <= set(pairs(path))
    assert len(path) <= 10
    state = CatalogState()
    for step in path:
        assert step in state.enabled(3)
        state = state.advance(step)


def test_prior_random_failure_is_not_masked_or_replayed():
    def fail():
        raise RuntimeError('base failure')

    with pytest.raises(RuntimeError, match='base failure'):
        guide(fail, lambda _: pytest.fail('unexpected replay'), budget=32, **CATALOG)


@pytest.mark.parametrize('fault', [None, 'wrong transition', 'dispatch failed'])
def test_artifact_records_the_frozen_plan_and_only_credits_completed_histories(tmp_path, monkeypatch, fault):
    output = tmp_path / 'catalog.json'
    monkeypatch.delenv('LANGBOT_GUIDANCE_DIR', raising=False)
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
        guide(lambda: collector.value(_stats()), replay, budget=3, **CATALOG)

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


def test_regression_must_be_executable_even_if_its_pairs_were_seen():
    options = dict(CATALOG, regression=(Step('create', 0), Step('retry', 0)))
    with pytest.raises(ValueError, match='Unreachable'):
        guide(lambda: collector.value(_stats()), lambda _: pytest.fail('unexpected replay'), budget=3, **options)


def test_reports_are_independent_and_required(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('LANGBOT_GUIDANCE_DIR', str(tmp_path))
    monkeypatch.setenv('SEMANTIC_SEED', '42')
    monkeypatch.setenv('GITHUB_SHA', 'candidate')
    with pytest.raises(FileNotFoundError):
        verify(tmp_path, '42', 'candidate')
    for name, (depth, budget) in REQUIRED.items():
        options = dict(CATALOG, name=name, depth=depth)
        guide(lambda: collector.value(_stats()), pairs, budget=budget, **options)
    verify(tmp_path, '42', 'candidate')
    assert capsys.readouterr().out.count('after 40 random histories') == len(REQUIRED)
    report = json.loads((tmp_path / 'catalog-guidance.json').read_text())
    for change in (
        {'status': 'running'},
        {'status': 'failed'},
        {'machine': 'schedule'},
        {'seed': 'old'},
        {'commit': 'old'},
        {'random_histories': 39},
        {'random_hits': {}},
        {'random_hits': {'start -> create': 39}},
        {'budget': 31},
        {'plan': []},
        {'completed': 0},
        {'covered': 1},
        {'remaining': ['start -> create']},
    ):
        with pytest.raises(ValueError):
            summary(report | change, 'catalog', '42', 'candidate')
