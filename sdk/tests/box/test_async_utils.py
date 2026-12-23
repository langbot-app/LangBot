import asyncio

import pytest

from langbot_plugin.box.async_utils import (
    await_shielded_background_detach,
    await_shielded_bounded_cleanup,
    await_shielded_deferred_cancel,
)

pytestmark = pytest.mark.anyio


async def test_result_and_exception():
    assert await await_shielded_deferred_cancel(asyncio.sleep(0, result=42)) == 42

    async def fail():
        raise ValueError("inner")

    with pytest.raises(ValueError, match="inner"):
        await await_shielded_deferred_cancel(fail())


async def test_repeated_cancellation_waits_even_for_late_failure():
    inner = asyncio.get_running_loop().create_future()
    outer = asyncio.create_task(await_shielded_deferred_cancel(inner))
    await asyncio.sleep(0)
    for _ in range(3):
        outer.cancel()
        await asyncio.sleep(0)
        assert not outer.done() and not inner.done()
    inner.set_exception(ValueError("late"))
    with pytest.raises(asyncio.CancelledError):
        await outer


@pytest.mark.parametrize("bounded", [True, False])
async def test_detach_leaves_inner_running(bounded):
    inner = asyncio.get_running_loop().create_future()
    if bounded:
        with pytest.raises(asyncio.TimeoutError):
            await await_shielded_bounded_cleanup(inner, timeout=0)
    else:
        outer = asyncio.create_task(await_shielded_background_detach(inner))
        await asyncio.sleep(0)
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
    assert not inner.done()
    inner.set_exception(ValueError("late"))
    await asyncio.sleep(0)


async def test_completion_reports_cancellation_without_losing_created_resource():
    from langbot_plugin.box.async_utils import wait_shielded_completion

    task = asyncio.get_running_loop().create_future()
    waiter = asyncio.create_task(wait_shielded_completion(task))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0)
    assert not waiter.done()
    task.set_result("created")
    assert isinstance(await waiter, asyncio.CancelledError)
    assert task.result() == "created"


async def test_bounded_cleanup_cancellation_and_result():
    task = asyncio.get_running_loop().create_future()
    waiter = asyncio.create_task(await_shielded_bounded_cleanup(task, timeout=10))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not task.done()
    task.set_result("done")
    assert await await_shielded_bounded_cleanup(task, timeout=1) == "done"
