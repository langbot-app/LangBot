"""Compare equivalent turns, usage windows and provider receipts across reporting paths."""

from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.provider.message import Message
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.http.controller.groups.monitoring import parse_iso_datetime
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.api.http.service.monitoring_traffic import get_traffic_series
from langbot.pkg.entity.persistence.monitoring import MonitoringLLMCall, MonitoringMessage
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.daily.semantic.test_dialogs import DIALOGS, OWNER, START as TURN_START, _history
from tests.daily.semantic.test_model_dispatch import CTX, _ask, _chat, _workflow
from tests.daily.semantic.test_usage_reports import START, _call
from tests.factories import text_query

pytestmark = pytest.mark.daily_semantic

offsets = st.sampled_from((-720, -210, 330, 345, 480, 840))


def _in_zone(stamp, offset):
    return stamp.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(minutes=offset)))


@pytest.mark.contract('semantic_reporting_export_partitions')
@semantic_examples
@given(
    boundary=st.integers(1, 4),
    extra=st.lists(st.integers(0, 5), max_size=8),
    offset=offsets,
    limit=st.integers(1, 3),
)
@example(boundary=1, extra=[1, 1, 0, 4], offset=345, limit=1)
async def test_split_local_time_exports_preserve_turns_and_feedback(boundary, extra, offset, limit):
    # Include ties on the split and controls just outside the half-open export window.
    seconds = [-1, 0, boundary, boundary, *extra, 6]
    ids = [f'turn-{n:02}' for n in reversed(range(len(seconds)))]
    order = [key for t, key in sorted(zip(seconds, ids, strict=True)) if 0 <= t < 6]
    end = TURN_START + timedelta(seconds=6)
    async with _history(ids, seconds) as records:
        await records.give_feedback(OWNER, DIALOGS[0], ids[2], 'up', ' on boundary ')
        whole = await records.export(OWNER, since=TURN_START, until=end)
        assert whole['next'] is None
        assert [row['uuid'] for row in whole['records']] == order
        assert [(r['uuid'], r['feedback_note']) for r in whole['records'] if r['feedback']] == [(ids[2], 'on boundary')]

        local = _in_zone(TURN_START, offset)
        split = local + timedelta(seconds=boundary)
        merged = []
        for since, until in ((local, split), (split, _in_zone(end, offset))):
            cursor = None
            for _ in range(len(ids)):
                page = await records.export(OWNER, since=since, until=until, after=cursor, limit=limit)
                assert 0 < len(page['records']) <= limit
                merged.extend(page['records'])
                cursor = page['next']
                if not cursor:
                    break
            assert not cursor
        assert merged == whole['records']


async def _window(service, start, end, offset):
    filters = {
        'start_time': parse_iso_datetime(_in_zone(start, offset).isoformat()),
        'end_time': parse_iso_datetime(_in_zone(end, offset).isoformat()),
        'bot_ids': ['sales'],
    }
    export = await service.export_llm_calls('shop', **filters)
    usage = await service.get_token_statistics('shop', **filters)
    traffic = await get_traffic_series(service.ap, 'shop', **filters)
    totals = usage['summary']
    assert not traffic['truncated']
    assert sum(p['llm_calls'] for p in traffic['points']) == len(export) == totals['total_calls']
    return {r['id'] for r in export}, (totals['total_calls'], totals['error_calls'], totals['total_tokens'])


@pytest.mark.contract('semantic_reporting_usage_windows')
@semantic_examples
@given(
    calls=st.lists(st.tuples(st.integers(-2, 2), st.booleans(), st.integers(0, 30)), max_size=6),
    offset=offsets,
    hour=st.integers(1, 25),
)
@example(calls=[(-1, False, 11), (0, True, 8), (0, False, 10), (1, True, 0)], offset=-210, hour=1)
async def test_usage_and_traffic_recompose_across_local_time_windows(calls, offset, hour):
    split = START + timedelta(hours=hour)
    end = split + timedelta(hours=1)
    rows = [_call('first', START, 'a', 'success', 1, 2), _call('last', end, 'b', 'error', 10, 8)]
    for i, (us, ok, amount) in enumerate([(0, True, 3), *calls]):
        rows.append(_call(i, split + timedelta(microseconds=us), 'a', 'success' if ok else 'error', amount, 0))
    expected_ids = {row['id'] for row in rows}
    before_split = {row['id'] for row in rows if row['timestamp'] < split}
    expected = (
        len(rows),
        sum(row['status'] == 'error' for row in rows),
        sum(row['total_tokens'] for row in rows if row['status'] == 'success'),
    )
    rows.extend(
        [
            _call('bot', split, 'a', 'success', 50, 50, bot_id='other'),
            _call('tenant', split, 'a', 'success', 50, 50, workspace_uuid='other'),
            _call('outside', end + timedelta(microseconds=1), 'a', 'success', 50, 50),
        ]
    )
    async with storage(MonitoringMessage, MonitoringLLMCall) as db:
        await db.execute_async(sa.insert(MonitoringLLMCall), rows)
        service = MonitoringService(SimpleNamespace(persistence_mgr=db))
        full_ids, whole = await _window(service, START, end, 0)
        assert (full_ids, whole) == (expected_ids, expected)
        # Monitoring endpoints use an inclusive end, unlike assistant record exports.
        first_ids, first = await _window(service, START, split - timedelta(microseconds=1), offset)
        last_ids, last = await _window(service, split, end, offset)
        assert first_ids == before_split
        assert first_ids.isdisjoint(last_ids)
        assert first_ids | last_ids == full_ids
        assert tuple(a + b for a, b in zip(first, last, strict=True)) == whole


@pytest.mark.contract('semantic_reporting_workflow_usage')
@semantic_examples
@given(prompt=st.integers(0, 40), completion=st.integers(0, 40), extra=st.integers(0, 9), reported=st.booleans())
@example(prompt=0, completion=0, extra=8, reported=True)
@example(prompt=3, completion=1, extra=0, reported=False)
async def test_workflow_and_chat_attribute_the_same_provider_usage(prompt, completion, extra, reported):
    usage = {'prompt_tokens': prompt, 'completion_tokens': completion}
    total = prompt + completion
    if reported:
        total += extra
        usage['total_tokens'] = total

    async with _workflow() as (ap, invoke):
        async with ap.persistence_mgr.get_db_engine().begin() as connection:
            await connection.run_sync(MonitoringLLMCall.__table__.create)
        service = ap.monitoring_service = MonitoringService(ap)
        key = await _chat(ap, 'primary', 'shop-assistant')
        model = await ap.model_mgr.get_model_by_uuid(CTX, key)
        query = text_query('hello', pipeline_uuid='direct', workspace_uuid=CTX.workspace_uuid)
        object.__setattr__(query, '_execution_context', CTX)
        reply = Message(role='assistant', content='answer')
        with patch.object(model.provider.requester, 'invoke_llm', return_value=(reply, usage)) as provider:
            direct = await model.provider.invoke_llm(query, model, [Message(role='user', content='hello')])
            workflow = await _ask(invoke, key, 'hello')
            assert direct.content == workflow['message']['content'] == 'answer'
            assert provider.await_count == 2

        calls = await service.export_llm_calls(CTX)
        assert len(calls) == 2
        counts = {
            row['pipeline_id']: (row['model_name'], row['input_tokens'], row['output_tokens'], row['total_tokens'])
            for row in calls
        }
        assert counts['direct'] == ('shop-assistant', prompt, completion, total)
        assert counts['orders'] == counts['direct']
        report = await service.get_token_statistics(CTX)
        assert report['summary']['total_calls'] == 2
        assert report['summary']['total_tokens'] == 2 * total
        assert report['summary']['zero_token_success_calls'] == (2 if total == 0 else 0)
