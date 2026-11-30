"""Dependency-light scheduled task kernel.

The package intentionally contains no persistence or business-module imports.
Adapters provide the repository and action executors at composition time.
"""

from .clock import Clock, FakeClock, SystemClock
from .engine import ScheduleManager, SchedulerEngine
from .parser import CronParser, ScheduleParser, ScheduleSpec, parse_schedule, preview_next_runs
from .spi import (
    AdmissionChecker,
    AlertNotifier,
    DefaultAdmissionChecker,
    ErrorBucket,
    ExecutorRegistry,
    RecursionGuard,
    ScheduledActionExecutor,
    ScheduledExecutionContext,
    ScheduledExecutionResult,
)
from .wheel import WindowedTimingWheel, WheelEntry

__all__ = [
    'AdmissionChecker',
    'AlertNotifier',
    'DefaultAdmissionChecker',
    'Clock',
    'ErrorBucket',
    'ExecutorRegistry',
    'CronParser',
    'FakeClock',
    'RecursionGuard',
    'ScheduleManager',
    'ScheduleParser',
    'ScheduleSpec',
    'ScheduledActionExecutor',
    'ScheduledExecutionContext',
    'ScheduledExecutionResult',
    'SchedulerEngine',
    'SystemClock',
    'WheelEntry',
    'WindowedTimingWheel',
    'parse_schedule',
    'preview_next_runs',
]
