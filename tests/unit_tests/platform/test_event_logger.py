"""Unit tests for EventLogger concurrency safety and local file:// image handling."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.context import ExecutionContext, PrincipalContext, PrincipalType
from langbot.pkg.platform.logger import DELETE_COUNT_PER_TIME, EventLogger, MAX_LOG_COUNT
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
