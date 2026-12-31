from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from tests.utils.required_suites import REQUIRED_CONTRACTS
from tools import ci_daily_semantic as daily


def collection():
    def item(name, contract):
        return SimpleNamespace(nodeid=name, iter_markers=lambda _: [SimpleNamespace(args=(contract,))])

    return SimpleNamespace(
        items=[item('b.py::test_b', 'b'), item('a.py::test_x', 'a'), item('a.py::test_y', 'a')],
        config=SimpleNamespace(
            option=SimpleNamespace(keyword='', deselect=[], collectonly=False, markexpr='daily_semantic'),
            hook=Mock(),
        ),
    )


def test_batches_require_the_whole_suite_then_keep_modules_together(monkeypatch):
    monkeypatch.setitem(REQUIRED_CONTRACTS, 'daily_semantic', {'a', 'b'})
    batches = [daily.Batch(index) for index in range(2)]
    for batch in batches:
        session = collection()
        batch.pytest_collection_finish(session)
        assert list(batch.items) == [item.nodeid for item in session.items]
    assert batches[0].collected == batches[1].collected == ['a.py::test_x', 'a.py::test_y', 'b.py::test_b']
    assert list(batches[0].items) == ['a.py::test_x', 'a.py::test_y']
    assert list(batches[1].items) == ['b.py::test_b']

    session = collection()
    session.items.pop(0)
    with pytest.raises(pytest.UsageError, match='missing contracts'):
        daily.Batch(0).pytest_collection_finish(session)
    session = collection()
    session.config.option.keyword = 'test_b'
    with pytest.raises(pytest.UsageError, match='complete semantic selection'):
        daily.Batch(1).pytest_collection_finish(session)


def test_batch_forwards_the_replay_seed_and_keeps_the_required_policy(tmp_path, monkeypatch):
    def run(args, plugins):
        (batch,) = plugins
        assert batch.suite == 'daily_semantic'
        assert 'tests/daily/semantic' in args
        assert '--hypothesis-seed=4261' in args
        assert '--hypothesis-show-statistics' in args
        assert f'--junitxml={tmp_path}/semantic-1.xml' in args
        return 1

    monkeypatch.setattr(pytest, 'main', run)
    assert daily.run_batch(1, tmp_path, '4261')[0] == 1


def reports(folder):
    for name in ('a', 'b'):
        path = folder / f'{name}.xml'
        path.write_text(
            f'<testsuites><testsuite><testcase classname="{name}" name="test_it"/></testsuite></testsuites>'
        )
        yield [0, ['a.py::test_it', 'b.py::test_it'], [f'{name}.py::test_it'], path, 1.0]


def test_combined_junit_requires_each_collected_id_once(tmp_path):
    output = tmp_path / 'combined.xml'
    daily.combine(list(reports(tmp_path)), output)
    assert [case.attrib['classname'] for case in ET.parse(output).iter('testcase')] == ['a', 'b']


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'collection', 'exit', 'skipped', 'wrong report'])
def test_incomplete_or_mismatched_batches_cannot_pass(tmp_path, fault):
    a, b = reports(tmp_path)
    if fault == 'duplicate':
        b = a
    elif fault == 'collection':
        b[1].append('extra.py::test_it')
    elif fault == 'exit':
        b[0] = 1
    elif fault == 'skipped':
        b[3].write_text(b[3].read_text().replace('/>', '><skipped/></testcase>'))
    elif fault == 'wrong report':
        b[3] = a[3]
    output = tmp_path / 'combined.xml'
    with pytest.raises(ValueError):
        daily.combine([a] if fault == 'missing' else [a, b], output)
    assert not output.exists()
