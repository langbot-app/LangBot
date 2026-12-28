"""Terminal monitoring must not prevent query cleanup."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.pipeline.monitoring_helper import MonitoringHelper
from langbot.pkg.pipeline.pipelinemgr import RuntimePipeline


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, RuntimeError('stage'), asyncio.CancelledError()])
async def test_terminal_cleanup(sample_query, failure):
    sample_query.variables['_monitoring_message_id'] = 'original'
    service = SimpleNamespace(update_message_status=AsyncMock())
    app = SimpleNamespace(
        monitoring_service=service, logger=Mock(), query_pool=SimpleNamespace(remove_query=AsyncMock())
    )
    runtime = SimpleNamespace(
        ap=app, _assert_execution_active=AsyncMock(), _process_query_body=AsyncMock(side_effect=failure)
    )
    if failure:
        with pytest.raises(type(failure)):
            await RuntimePipeline._process_query(runtime, sample_query)
    else:
        await RuntimePipeline._process_query(runtime, sample_query)
    assert service.update_message_status.await_args.kwargs['status'] == ('error' if failure else 'success')
    app.query_pool.remove_query.assert_awaited_once_with(sample_query)


@pytest.mark.asyncio
@pytest.mark.parametrize('failures', [1, 3])
async def test_terminal_write_retries_are_bounded(sample_query, failures):
    service = SimpleNamespace(update_message_status=AsyncMock(side_effect=[RuntimeError('db')] * failures + [None]))
    app = SimpleNamespace(monitoring_service=service, logger=Mock())
    await MonitoringHelper.finish_query(app, sample_query, 'original', 'error')
    assert service.update_message_status.await_count == min(failures + 1, 3)


@pytest.mark.asyncio
async def test_stale_placement_does_not_write(sample_query):
    sample_query.variables['_monitoring_message_id'] = 'original'
    service = SimpleNamespace(update_message_status=AsyncMock())
    app = SimpleNamespace(
        monitoring_service=service, logger=Mock(), query_pool=SimpleNamespace(remove_query=AsyncMock())
    )
    runtime = SimpleNamespace(
        ap=app, _assert_execution_active=AsyncMock(side_effect=RuntimeError('stale')), _process_query_body=AsyncMock()
    )
    await RuntimePipeline._process_query(runtime, sample_query)
    service.update_message_status.assert_not_awaited()
    app.query_pool.remove_query.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'veto,cancel_adapter,stage_error', [(True, False, False), (False, True, False), (False, False, True)]
)
async def test_real_body_early_exits(sample_query, veto, cancel_adapter, stage_error):
    service = SimpleNamespace(
        update_message_status=AsyncMock(), record_message=AsyncMock(return_value='original'), record_error=AsyncMock()
    )
    event = SimpleNamespace(is_prevented_default=lambda: veto, event=sample_query)
    app = SimpleNamespace(
        monitoring_service=service,
        logger=Mock(),
        query_pool=SimpleNamespace(remove_query=AsyncMock()),
        plugin_connector=SimpleNamespace(emit_event=AsyncMock(return_value=event)),
    )
    runtime = object.__new__(RuntimePipeline)
    runtime.ap = app
    runtime.pipeline_entity = SimpleNamespace(uuid='pipeline')
    runtime._assert_execution_active = AsyncMock()
    runtime._record_lane_failure = Mock()
    runtime._execute_from_stage = AsyncMock(side_effect=RuntimeError('stage') if stage_error else None)
    sample_query.pipeline_config = {}
    sample_query.adapter.on_monitoring_message_created = AsyncMock(
        side_effect=asyncio.CancelledError() if cancel_adapter else None
    )
    sample_query.variables['public'] = 'not processed'
    if cancel_adapter:
        with pytest.raises(asyncio.CancelledError):
            await runtime._process_query(sample_query)
    else:
        await runtime._process_query(sample_query)
    assert service.update_message_status.await_args.kwargs['status'] == (
        'error' if cancel_adapter or stage_error else 'success'
    )
    assert 'variables' not in service.update_message_status.await_args.kwargs
    app.query_pool.remove_query.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, TimeoutError(), asyncio.CancelledError()])
async def test_success_persists_public_variables_once_before_the_response(sample_query, failure):
    status = AsyncMock(side_effect=[failure, None] if failure else None)
    writes_at_response = []

    async def record_message(context, **fields):
        if fields.get('role') == 'assistant':
            writes_at_response.append(status.await_count)
        return 'original'

    service = SimpleNamespace(update_message_status=status, record_message=AsyncMock(side_effect=record_message))
    app = SimpleNamespace(
        monitoring_service=service, logger=Mock(), query_pool=SimpleNamespace(remove_query=AsyncMock())
    )
    runtime = object.__new__(RuntimePipeline)
    runtime.ap = app
    runtime.pipeline_entity = SimpleNamespace(uuid='pipeline')
    runtime._assert_execution_active = AsyncMock()
    runtime._record_lane_failure = Mock()
    sample_query.pipeline_config = {}
    object.__setattr__(sample_query, '_message_received_dispatched', True)

    async def process(index, query):
        query.variables.update(public='你好', _private='secret')
        query.resp_messages = ['reply']

    runtime._execute_from_stage = process
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await runtime._process_query(sample_query)
        assert status.await_args.kwargs['status'] == 'error'
        assert 'variables' not in status.await_args.kwargs
        assert service.record_message.await_count == 1
    else:
        await runtime._process_query(sample_query)
        assert status.await_args.kwargs['status'] == 'success'
        assert status.await_args.kwargs['level'] == 'info'
        assert status.await_args.kwargs['variables'] == '{"public": "你好"}'
        assert writes_at_response == [status.await_count]
        assert service.record_message.await_args.kwargs['parent_message_id'] == 'original'
    assert status.await_count == (2 if failure else 1)
    app.query_pool.remove_query.assert_awaited_once_with(sample_query)


@pytest.mark.asyncio
async def test_rejected_variables_do_not_leave_a_successful_message_pending(sample_query):
    attempts = []

    async def update(context, **fields):
        attempts.append(fields)
        if 'variables' in fields:
            raise ValueError('storage rejected optional variables')

    app = SimpleNamespace(monitoring_service=SimpleNamespace(update_message_status=update), logger=Mock())
    sample_query.variables['public'] = 'result'
    await MonitoringHelper.finish_query(app, sample_query, 'original', 'success', save_variables=True)
    first, retry, last = attempts
    assert first == retry and 'variables' in first
    assert last == {key: value for key, value in first.items() if key != 'variables'}
    assert last['status'] == 'success'
    app.logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_unserializable_variables_do_not_prevent_completion(sample_query):
    service = SimpleNamespace(update_message_status=AsyncMock())
    app = SimpleNamespace(monitoring_service=service, logger=Mock())
    sample_query.variables['cycle'] = sample_query.variables
    await MonitoringHelper.finish_query(app, sample_query, 'original', 'success', save_variables=True)
    service.update_message_status.assert_awaited_once()
    assert service.update_message_status.await_args.kwargs['status'] == 'success'
    assert 'variables' not in service.update_message_status.await_args.kwargs


@pytest.mark.asyncio
async def test_error_detail_survives_status_write_failure(sample_query):
    sample_query.variables['_monitoring_message_id'] = 'original'
    service = SimpleNamespace(
        update_message_status=AsyncMock(side_effect=RuntimeError('db')),
        record_message=AsyncMock(return_value='detail'),
        record_error=AsyncMock(),
    )
    app = SimpleNamespace(monitoring_service=service, logger=Mock())
    assert (
        await MonitoringHelper.record_query_error(
            app, sample_query, 'bot', 'bot', 'pipeline', 'pipeline', ValueError('failed')
        )
        == 'detail'
    )
    service.record_error.assert_awaited_once()
