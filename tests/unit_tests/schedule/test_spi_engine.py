import datetime as dt

import pytest

from langbot.pkg.schedule.engine import CircuitBreaker
from langbot.pkg.schedule.spi import (
    ErrorBucket,
    ExecutorRegistry,
    RecursionGuard,
    ScheduledExecutionResult,
)


def test_registry_requires_explicit_action_executor():
    registry = ExecutorRegistry()
    with pytest.raises(LookupError):
        registry.require('missing')


def test_error_buckets_and_circuit_state_machine():
    breaker = CircuitBreaker(threshold=2, cooldown_seconds=60)
    now = dt.datetime(2026, 1, 1)
    failed = ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID)
    assert breaker.record(failed, now) is None
    assert breaker.record(failed, now) == 'open'
    assert not breaker.before(now + dt.timedelta(seconds=1))
    assert breaker.before(now + dt.timedelta(seconds=60))
    assert breaker.state == 'half_open'
    assert breaker.record(ScheduledExecutionResult.success(), now + dt.timedelta(seconds=60)) is None
    assert breaker.state == 'closed'


def test_recursion_guard_requires_explicit_allow_and_forbids_self_loop():
    guard = RecursionGuard()
    assert not guard.check(origin_schedule_task_uuid='a', target_task_uuid='b', trigger_depth=1, explicit_allow=False)
    assert guard.check(origin_schedule_task_uuid='a', target_task_uuid='b', trigger_depth=2, explicit_allow=True)
    assert not guard.check(origin_schedule_task_uuid='a', target_task_uuid='b', trigger_depth=3, explicit_allow=True)
    assert not guard.check(origin_schedule_task_uuid='a', target_task_uuid='a', trigger_depth=1, explicit_allow=True)
