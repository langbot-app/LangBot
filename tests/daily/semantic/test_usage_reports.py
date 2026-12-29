"""Reconcile monitoring cards, histories and exports with a generated event ledger."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.api.http.service.monitoring_traffic import get_traffic_series
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.monitoring import (
    MonitoringEmbeddingCall,
    MonitoringFeedback,
    MonitoringLLMCall,
    MonitoringMessage,
    MonitoringSession,
)
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage

pytestmark = pytest.mark.daily_semantic
START = datetime(2028, 2, 29, 23)
SCOPE = dict(
    workspace_uuid='shop', bot_id='sales', bot_name='Sales', pipeline_id='p', pipeline_name='P', session_id='s'
)


def _call(index, stamp, model, status, prompt, output, **scope):
    return {
        **SCOPE,
        'id': f'call-{index}',
        'timestamp': stamp,
        'model_name': model,
        'input_tokens': prompt,
        'output_tokens': output,
        'total_tokens': prompt + output,
        'duration': 100,
        'status': status,
        **scope,
    }


call = st.tuples(
    st.sampled_from(('a', 'b', 'c', 'd')),
    st.sampled_from(('success', 'error')),
    st.sampled_from((-1, 0, 1, 3599, 3600, 7200, 86400, 90000, 176400, 176401)),
    st.integers(0, 15),
    st.integers(0, 15),
)


@pytest.mark.contract('semantic_model_usage_buckets')
@semantic_examples
@given(calls=st.lists(call, min_size=1, max_size=18), model_cap=st.integers(1, 3), bucket_cap=st.integers(1, 3))
@example(
    calls=[
        ('c', 'error', 0, 10, 10),
        ('c', 'success', 1, 0, 0),
        ('b', 'success', 3599, 3, 4),
        ('a', 'success', 3600, 2, 5),
        ('b', 'error', 176400, 50, 50),
    ],
    model_cap=1,
    bucket_cap=2,
)
async def test_model_rank_and_latest_buckets_do_not_limit_usage_totals(calls, model_cap, bucket_cap):
    # Failed requests count toward call volume even if their provider returned token numbers.
    by_model, hourly, daily = (defaultdict(Counter) for _ in range(3))
    totals = Counter()
    rows = []
    end = START + timedelta(hours=49)
    for index, (model, status, second, prompt, output) in enumerate(calls):
        stamp = START + timedelta(seconds=second)
        rows.append(_call(index, stamp, model, status, prompt, output))
        if START <= stamp <= end:
            delta = Counter(calls=1)
            if status == 'success':
                delta.update(input_tokens=prompt, output_tokens=output, zero=int(prompt + output == 0))
            else:
                delta.update(errors=1)
            totals.update(delta)
            by_model[model].update(delta)
            hourly[stamp.strftime('%Y-%m-%d %H:00')].update(delta)
            daily[stamp.date().isoformat()].update(delta)

    rows.append(_call('outside', START, 'a', 'success', 999, 999, workspace_uuid='other'))
    limits = {'page_rows': model_cap, 'timeseries_buckets': bucket_cap}
    config = SimpleNamespace(data={'monitoring': {'query_limits': limits}})
    async with storage(MonitoringLLMCall) as manager:
        await manager.execute_async(sa.insert(MonitoringLLMCall), rows)
        service = MonitoringService(SimpleNamespace(persistence_mgr=manager, instance_config=config))

        def usage(counts):
            return (
                counts['calls'],
                counts['input_tokens'],
                counts['output_tokens'],
                counts['input_tokens'] + counts['output_tokens'],
            )

        order = sorted(by_model, key=lambda m: (-usage(by_model[m])[-1], m))
        for bucket, series in [('hour', hourly), ('day', daily)]:
            report = await service.get_token_statistics('shop', start_time=START, end_time=end, bucket=bucket)
            summary = report['summary']
            assert (
                summary['total_calls'],
                summary['total_input_tokens'],
                summary['total_output_tokens'],
                summary['total_tokens'],
            ) == usage(totals)
            assert summary['error_calls'] == totals['errors']
            assert summary['zero_token_success_calls'] == totals['zero']
            assert report['by_model_truncated'] == (len(order) > model_cap)
            assert [
                (
                    m['model_name'],
                    m['calls'],
                    m['input_tokens'],
                    m['output_tokens'],
                    m['total_tokens'],
                    m['error_calls'],
                )
                for m in report['by_model']
            ] == [(m, *usage(by_model[m]), by_model[m]['errors']) for m in order[:model_cap]]
            assert report['timeseries_truncated'] == (len(series) > bucket_cap)
            assert [
                (p['bucket'], p['calls'], p['input_tokens'], p['output_tokens'], p['total_tokens'])
                for p in report['timeseries']
            ] == [(key, *usage(series[key])) for key in sorted(series)[-bucket_cap:]]


# Root outcomes are independent of the assistant reply and any individual model calls.
execution = st.tuples(
    st.sampled_from(('success', 'error', 'pending')),
    st.sampled_from(('sales', 'support')),
    st.sampled_from(('p', 'q')),
    st.integers(-1, 3),
    st.booleans(),
)


@pytest.mark.contract('semantic_monitoring_traffic')
@semantic_examples
@given(events=st.lists(execution, min_size=1, max_size=8), status=st.sampled_from(('completed', 'failed', 'running')))
@example(
    events=[
        ('error', 'sales', 'p', -1, True),
        ('success', 'sales', 'p', 0, False),
        ('error', 'support', 'p', 1, True),
        ('error', 'sales', 'p', 2, False),
        ('error', 'sales', 'q', 2, True),
    ],
    status='failed',
)
async def test_execution_filtered_cards_and_traffic_count_each_linked_call_once(events, status):
    messages, calls = [], []
    selected, message_counts, call_counts = set(), Counter(), Counter()
    expected_status = {'completed': 'success', 'failed': 'error', 'running': 'pending'}[status]
    for index, (outcome, bot, processor, hour, success) in enumerate(events):
        root, reply = f'question-{index}', f'answer-{index}'
        matches = bot == 'sales' and processor == 'p' and outcome == expected_status
        for key, offset, parent in [(root, hour, None), (reply, hour + 1, root)]:
            stamp = START + timedelta(hours=offset)
            messages.append(
                {
                    **SCOPE,
                    'bot_id': bot,
                    'pipeline_id': processor,
                    'id': key,
                    'timestamp': stamp,
                    'role': 'assistant' if parent else 'user',
                    'parent_message_id': parent,
                    'status': 'success' if parent else outcome,
                    'message_content': key,
                    'level': 'info',
                }
            )
            if matches and 0 <= offset <= 3:
                message_counts[offset] += 1
        # The call can be recorded against the reply after its root leaves the time window.
        # Some legacy calls only identify their processor via the owning message.
        calls.append(
            _call(
                index,
                START + timedelta(hours=hour + 1),
                'm',
                'success' if success else 'error',
                2,
                1,
                message_id=reply,
                bot_id=bot,
                pipeline_id='' if success else processor,
            )
        )
        if matches and 0 <= hour + 1 <= 3:
            selected.add(f'call-{index}')
            call_counts[hour + 1] += 1

    async with storage(
        MonitoringMessage, MonitoringLLMCall, MonitoringEmbeddingCall, MonitoringSession, AgentRun
    ) as db:
        await db.execute_async(sa.insert(MonitoringMessage), messages)
        await db.execute_async(sa.insert(MonitoringLLMCall), calls)
        service = MonitoringService(SimpleNamespace(persistence_mgr=db))
        filters = dict(
            bot_ids=['sales'],
            pipeline_ids=['p'],
            start_time=START,
            end_time=START + timedelta(hours=3),
            execution_statuses=[status],
        )
        overview = await service.get_overview_metrics('shop', **filters)
        traffic = await get_traffic_series(service.ap, 'shop', **filters)
        page, count = await service.get_llm_calls('shop', **filters)
        tokens = await service.get_token_statistics('shop', **filters)
        assert count == overview['llm_calls'] == tokens['summary']['total_calls'] == len(selected)
        assert {row['id'] for row in page} == selected
        assert overview['total_messages'] == sum(message_counts.values())
        assert traffic['points'] == [
            dict(
                timestamp=(START + timedelta(hours=i)).isoformat() + 'Z',
                messages=message_counts[i],
                llm_calls=call_counts[i],
            )
            for i in range(4)
        ]
        assert tokens['summary']['total_tokens'] == sum(
            row['total_tokens'] for row in calls if row['id'] in selected and row['status'] == 'success'
        )


@pytest.mark.contract('semantic_monitoring_feedback')
@semantic_examples
@given(actions=st.lists(st.tuples(st.integers(0, 3), st.integers(1, 3)), min_size=1, max_size=12))
@example(actions=[(0, 1), (0, 2), (1, 1), (2, 2), (1, 3), (1, 3), (1, 2)])
async def test_platform_rating_replays_preserve_origin_and_reconcile_exports(actions):
    ctx = ExecutionContext(instance_uuid='local', workspace_uuid='shop', placement_generation=1)
    other = ExecutionContext(instance_uuid='local', workspace_uuid='other', placement_generation=1)
    ledger = {}
    async with storage(MonitoringFeedback) as db:
        service = MonitoringService(SimpleNamespace(persistence_mgr=db))
        await service.record_feedback(other, '0', 1, bot_id='sales')
        for index, (item, vote) in enumerate(actions):
            key, note = str(item), f'note {index}'
            bot = 'sales' if item % 2 == 0 else 'support'
            # Follow-up callbacks can omit the bot and user that originated the feedback.
            origin = {} if key in ledger else dict(bot_id=bot, bot_name=bot, user_id=item)
            record = await service.record_feedback(ctx, key, vote, feedback_content=note, **origin)
            if vote == 3:
                ledger.pop(key, None)
                assert record is None
            else:
                if key in ledger:
                    assert record == ledger[key][0]
                ledger[key] = (record, vote, note, bot, key)

        for bot in ('sales', 'support'):
            expected = {key: row for key, row in ledger.items() if row[3] == bot}
            stats = await service.get_feedback_stats(ctx, bot_ids=[bot])
            rows, total = await service.get_feedback_list(ctx, bot_ids=[bot])
            exported = await service.export_feedback(ctx, bot_ids=[bot])
            assert stats['total_feedback'] == total == len(expected) == len(rows) == len(exported)
            assert stats['total_likes'] == sum(row[1] == 1 for row in expected.values())
            assert stats['total_dislikes'] == sum(row[1] == 2 for row in expected.values())
            for batch in (rows, exported):
                assert {
                    row['feedback_id']: (
                        row['id'],
                        row['feedback_type'],
                        row['feedback_content'],
                        row['bot_id'],
                        row['user_id'],
                    )
                    for row in batch
                } == {
                    key: (rid, {1: 'like', 2: 'dislike'}[vote] if batch is exported else vote, note, name, user)
                    for key, (rid, vote, note, name, user) in expected.items()
                }
        assert (await service.get_feedback_stats(other))['total_likes'] == 1
