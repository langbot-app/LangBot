"""Unit tests for EventLogger concurrency safety and local file:// image handling."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.context import ExecutionContext, PrincipalContext, PrincipalType
from langbot.pkg.platform.logger import (
    DELETE_COUNT_PER_TIME,
    EventLog,
    EventLogger,
    EventLogLevel,
    MAX_LOG_COUNT,
    MAX_PENDING_IMAGE_DELETES,
)
import langbot_plugin.api.entities.builtin.platform.message as platform_message


def _make_logger() -> tuple[EventLogger, SimpleNamespace]:
    storage_mgr = SimpleNamespace(
        save_scoped=AsyncMock(side_effect=lambda _ctx, **kwargs: f'saved/{kwargs["key"]}'),
        delete_scoped_object_key=AsyncMock(),
    )
    ap = SimpleNamespace(storage_mgr=storage_mgr)
    ctx = ExecutionContext(
        instance_uuid='inst-1',
        workspace_uuid='ws-1',
        placement_generation=1,
        trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
    )
    return EventLogger(name='test-bot', ap=ap, execution_context=ctx, owner='bot-1'), storage_mgr


@pytest.mark.asyncio
async def test_event_logger_reads_file_url_image_from_base64_without_httpx():
    logger, storage_mgr = _make_logger()
    raw = b'\x89PNG\r\n\x1a\nfake-png'
    b64 = f'data:image/png;base64,{base64.b64encode(raw).decode()}'
    image = platform_message.Image(
        image_id='img-1',
        url='file:///tmp/lark_nonexistent.png',
        path='/tmp/lark_nonexistent.png',
        base64=b64,
    )

    await logger.info('image received', images=[image], message_session_id='group_1', no_throw=False)

    storage_mgr.save_scoped.assert_awaited_once()
    saved_kwargs = storage_mgr.save_scoped.await_args.kwargs
    assert saved_kwargs['value'] == raw
    assert saved_kwargs['key'].endswith('.png')
    assert len(logger.logs) == 1
    assert len(logger.logs[0].images) == 1


@pytest.mark.asyncio
async def test_event_logger_reads_file_url_from_local_path_when_base64_absent(tmp_path):
    logger, storage_mgr = _make_logger()
    img_path = tmp_path / 'sample.jpg'
    raw = b'\xff\xd8\xff\xe0jpeg-bytes'
    img_path.write_bytes(raw)
    image = platform_message.Image(
        image_id='img-2',
        url=f'file://{img_path}',
    )

    await logger.info('local path image', images=[image], message_session_id='group_2', no_throw=False)

    storage_mgr.save_scoped.assert_awaited_once()
    saved_kwargs = storage_mgr.save_scoped.await_args.kwargs
    assert saved_kwargs['value'] == raw
    assert saved_kwargs['key'].endswith('.jpg')


@pytest.mark.asyncio
async def test_event_logger_concurrent_truncation_never_raises_index_error():
    logger, storage_mgr = _make_logger()

    async def slow_delete(*_args, **_kwargs):
        await asyncio.sleep(0.001)

    storage_mgr.delete_scoped_object_key = AsyncMock(side_effect=slow_delete)
    raw = b'img'
    b64 = f'data:image/jpeg;base64,{base64.b64encode(raw).decode()}'
    total = MAX_LOG_COUNT + DELETE_COUNT_PER_TIME + 25

    await asyncio.gather(
        *(
            logger.info(
                f'msg-{i}',
                images=[platform_message.Image(url='file:///tmp/x.jpg', base64=b64)],
                message_session_id='group_concurrent',
                no_throw=False,
            )
            for i in range(total)
        )
    )

    assert len(logger.logs) <= MAX_LOG_COUNT
    assert logger.seq_id_inc == total
    evicted_count = total - len(logger.logs)
    assert evicted_count >= DELETE_COUNT_PER_TIME
    assert storage_mgr.delete_scoped_object_key.await_count == evicted_count


@pytest.mark.asyncio
async def test_event_logger_read_image_bytes_http_and_empty_fallback(monkeypatch):
    logger, storage_mgr = _make_logger()
    http_image = platform_message.Image(url='https://example.com/pic.png')
    fake_get_bytes = AsyncMock(return_value=(b'http-bytes', 'image/png'))
    monkeypatch.setattr(platform_message.Image, 'get_bytes', fake_get_bytes)

    await logger.info('remote image', images=[http_image], message_session_id='group_http', no_throw=False)

    fake_get_bytes.assert_awaited_once()
    assert storage_mgr.save_scoped.await_args.kwargs['value'] == b'http-bytes'

    monkeypatch.undo()
    empty_image = platform_message.Image()
    with pytest.raises(ValueError, match='Can not get bytes from image'):
        await logger._read_image_bytes(empty_image)


@pytest.mark.asyncio
@pytest.mark.parametrize(('cursor', 'expected'), [(5, [3, 4]), (7, [])])
async def test_stale_bot_log_cursor_returns_only_the_overlapping_history(cursor, expected):
    # A page can keep the previous adapter's cursor after a restart resets the log.
    logger, _ = _make_logger()
    for index in range(5):
        await logger.info(f'entry-{index}', no_throw=False)

    page, total = await logger.get_logs(cursor, 3)
    assert [entry.seq_id for entry in page] == expected
    assert total == 5


@pytest.mark.asyncio
async def test_event_logger_get_logs_and_explicit_truncate():
    logger, storage_mgr = _make_logger()

    # Empty log boundary
    assert await logger.get_logs(-1, 10) == ([], 0)

    for idx in range(5):
        await logger.info(f'entry-{idx}', message_session_id='s1', no_throw=False)

    latest, total = await logger.get_logs(-1, 2)
    assert total == 5
    assert [e.seq_id for e in latest] == [3, 4]

    # max_count == 0 returns empty slice
    assert await logger.get_logs(4, 0) == ([], 5)
    # Out-of-range future seq_id
    assert await logger.get_logs(100, 2) == ([], 5)

    # Seed beyond MAX_LOG_COUNT and call _truncate_logs() directly
    for seq in range(5, MAX_LOG_COUNT + 5):
        logger.logs.append(
            EventLog(
                seq_id=seq,
                timestamp=seq,
                level=EventLogLevel.INFO,
                text=f'seeded-{seq}',
                images=[f'key-{seq}'],
                message_session_id='s1',
            )
        )
    logger.seq_id_inc = MAX_LOG_COUNT + 5
    await logger._truncate_logs()
    assert len(logger.logs) == MAX_LOG_COUNT + 5 - DELETE_COUNT_PER_TIME
    assert storage_mgr.delete_scoped_object_key.await_count == DELETE_COUNT_PER_TIME - 5

    # Requesting evicted seq_id range returns empty
    evicted_logs, remaining_total = await logger.get_logs(0, 10)
    assert evicted_logs == []
    assert remaining_total == len(logger.logs)


def _seed_image_logs(logger: EventLogger, count: int, prefix: str = 'img') -> None:
    start_seq = logger.seq_id_inc
    for offset in range(count):
        seq = start_seq + offset
        logger.logs.append(
            EventLog(
                seq_id=seq,
                timestamp=seq,
                level=EventLogLevel.INFO,
                text=f'seeded-{seq}',
                images=[f'{prefix}-{seq}'],
                message_session_id='s-seed',
            )
        )
    logger.seq_id_inc = start_seq + count


@pytest.mark.asyncio
async def test_event_logger_continues_deleting_on_failure_and_retries_after_recovery():
    logger, storage_mgr = _make_logger()
    _seed_image_logs(logger, MAX_LOG_COUNT)

    attempts: list[str] = []
    removed: list[str] = []
    failed_once = False

    async def flaky_delete(_ctx, object_key: str, expected_owner_type: str = ''):
        nonlocal failed_once
        assert not logger._lock.locked()
        assert expected_owner_type == 'bot_log'
        attempts.append(object_key)
        if not failed_once:
            failed_once = True
            raise OSError('transient storage failure')
        removed.append(object_key)

    storage_mgr.delete_scoped_object_key = AsyncMock(side_effect=flaky_delete)

    # First text-only log triggers eviction of 50 entries; key 0 fails, keys 1..49 still clean up.
    await logger.info('after-full-1', message_session_id='s1')
    assert len(attempts) == DELETE_COUNT_PER_TIME
    assert len(removed) == DELETE_COUNT_PER_TIME - 1
    assert 'img-0' not in removed
    assert list(logger._pending_image_deletes) == ['img-0']

    # Second text-only log retries the failed key after storage recovery.
    await logger.info('after-full-2', message_session_id='s1')
    assert len(attempts) == DELETE_COUNT_PER_TIME + 1
    assert len(removed) == DELETE_COUNT_PER_TIME
    assert 'img-0' in removed
    assert list(logger._pending_image_deletes) == []


@pytest.mark.asyncio
async def test_event_logger_preserves_error_propagation_when_no_throw_is_false():
    logger, storage_mgr = _make_logger()
    _seed_image_logs(logger, MAX_LOG_COUNT, prefix='k')

    removed: list[str] = []
    fail_keys = {'k-0': OSError('first delete failed'), 'k-2': RuntimeError('second delete failed')}

    async def failing_delete(_ctx, object_key: str, expected_owner_type: str = ''):
        assert not logger._lock.locked()
        assert expected_owner_type == 'bot_log'
        if object_key in fail_keys:
            raise fail_keys.pop(object_key)
        removed.append(object_key)

    storage_mgr.delete_scoped_object_key = AsyncMock(side_effect=failing_delete)

    with pytest.raises(OSError, match='first delete failed'):
        await logger.info('strict-write', message_session_id='s1', no_throw=False)

    assert len(removed) == DELETE_COUNT_PER_TIME - 2
    assert list(logger._pending_image_deletes) == ['k-0', 'k-2']

    # Once recovered, the next write retries both failed keys without raising.
    await logger.info('strict-write-recovered', message_session_id='s1', no_throw=False)
    assert len(removed) == DELETE_COUNT_PER_TIME
    assert 'k-0' in removed and 'k-2' in removed
    assert list(logger._pending_image_deletes) == []


@pytest.mark.asyncio
async def test_event_logger_caps_pending_failed_delete_keys():
    logger, storage_mgr = _make_logger()
    storage_mgr.delete_scoped_object_key = AsyncMock(side_effect=OSError('persistent storage outage'))

    batches = (MAX_PENDING_IMAGE_DELETES // DELETE_COUNT_PER_TIME) + 3
    for _ in range(batches):
        _seed_image_logs(logger, MAX_LOG_COUNT - len(logger.logs) + 1, prefix='outage')
        await logger.info('trigger-eviction', message_session_id='s1')

    assert len(logger._pending_image_deletes) == MAX_PENDING_IMAGE_DELETES


@pytest.mark.asyncio
async def test_image_failures_are_summarized_across_bots(monkeypatch, caplog):
    monkeypatch.setattr('langbot.pkg.platform.logger._next_failure_warning', 0)
    image = platform_message.Image(url='file:///tmp/qr.png', base64='data:image/png;base64,aW1hZ2U=')
    for _ in range(3):
        logger, storage = _make_logger()
        storage.save_scoped.side_effect = RuntimeError('sensitive URL')
        await logger.info('image', images=[image])
        storage.save_scoped.assert_awaited_once()
    assert caplog.text.count('Could not save platform event log (RuntimeError)') == 1
    assert 'sensitive URL' not in caplog.text
    assert 'Traceback' not in caplog.text
    with pytest.raises(RuntimeError, match='sensitive URL'):
        await logger.info('strict', images=[image], no_throw=False)
