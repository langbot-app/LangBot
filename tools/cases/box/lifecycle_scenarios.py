"""Seeded scenario permutations with stable single-case replay."""

import asyncio
import random
import traceback

import pytest

from tools.base.deterministic_scheduler import CheckpointScheduler
from tools.capabilities.box.lifecycle_driver import LifecycleDriver

SCENARIOS = {
    'create': ('create_race',),
    'cancel': ('execution', 'cancel'),
    'cancel-start': ('cancelled_start',),
    'timeout': ('execution', 'timeout'),
    'upload-delete-reap': ('lease',),
    'failed-unknown': ('failed_start', 'unknown'),
    'failed-live': ('failed_start', 'live'),
    'sibling-timeout': ('sibling_timeout',),
    'same-binding': ('sibling_timeout', False, True),
    'close-recovery': ('sibling_timeout', True),
    'cleanup-cancel': ('cleanup',),
    'reconnect-verify': ('reconnect', '_verify_cloud_runtime'),
    'reconnect-sync': ('reconnect', '_sync_runtime_max_sessions'),
    'finish-acquire': ('managed', 'finish'),
    'cancel-acquire': ('managed', 'cancel'),
    'pause-resume': ('managed', 'pause_unknown'),
    'pause-checkpoint': ('managed', 'pause_checkpoint'),
    'kill-retry': ('managed', 'kill'),
}


CASES = SCENARIOS


class ReplayFailure(AssertionError):
    def __init__(self, seed, step, scenario, trace, error, selected, script):
        location = traceback.extract_tb(error.__traceback__)[-1]
        options = f' --scenario {selected}' if selected else ''
        if script:
            options += ' --script ' + ','.join(script)
        self.report = dict(
            seed=seed,
            step=step,
            scenario=scenario,
            trace=trace[-24:],
            where=f'{location.name}:{location.lineno}',
            error=f'{type(error).__name__}: {error}'[:500],
            replay=f'python -m tools.runners.box_dst --seed {seed} --steps {step}{options}',
        )
        super().__init__(self.report)


async def simulate(seed, steps, *, scenario=None, script=()):
    rng = random.Random(seed)
    scheduler = CheckpointScheduler(seed, script)
    deck = []
    step, name = 1, 'initialize'
    try:
        async with LifecycleDriver(scheduler).simulation() as driver:
            for step in range(1, steps + 1):
                if not deck:
                    deck = list(SCENARIOS)
                    rng.shuffle(deck)
                name = scenario or deck.pop()
                scheduler.trace.append(f'[{name}]')
                method, *args = CASES[name]
                async with asyncio.timeout(5):
                    await getattr(driver, method)(*args)
                driver.check()
    except (Exception, pytest.fail.Exception) as exc:
        raise ReplayFailure(seed, step, name, scheduler.trace, exc, scenario, script) from exc
    return scheduler.trace
