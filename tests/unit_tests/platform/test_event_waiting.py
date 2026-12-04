import asyncio

import pytest

from langbot.pkg.platform import event_waiting


async def test_a_waiting_event_lets_the_next_one_in():
    background, answered, log = set(), asyncio.Event(), []

    async def first():
        log.append('asked')
        event_waiting.release()
        await answered.wait()
        log.append('answered')

    async def second():
        log.append('answer')
        answered.set()
        return 'second'

    assert await event_waiting.handle(first, background) is None
    assert len(background) == 1
    assert await event_waiting.handle(second, background) == 'second'
    await asyncio.gather(*background)
    await asyncio.sleep(0)
    assert log == ['asked', 'answer', 'answered'] and not background


async def test_other_events_are_handled_in_order_and_report_failures():
    background = set()

    async def fails():
        raise ValueError('broken')

    with pytest.raises(ValueError, match='broken'):
        await event_waiting.handle(fails, background)
    assert not background


async def test_stopping_the_adapter_stops_the_event():
    stopped = []

    async def run():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.append(True)
            raise

    task = asyncio.create_task(event_waiting.handle(run, set()))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped == [True]


def test_releasing_outside_an_event_does_nothing():
    event_waiting.release()
