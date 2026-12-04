"""Dependency-light scheduled task kernel.

The package intentionally contains no persistence or business-module imports.
Adapters provide the repository and action executors at composition time.
"""

from .clock import Clock, FakeClock, SystemClock
from .engine import ScheduleManager, SchedulerEngine
from .parser import CronParser, ScheduleParser, ScheduleSpec, parse_schedule, preview_next_runs
from .reconciler import WorkflowScheduleReconciler
from .schemas import (
    ACTION_SPEC_ADAPTER,
    ActionSpec,
    AgentActionSpec,
    BotMessageActionSpec,
    BoxScriptActionSpec,
    PluginHandlerActionSpec,
    ResponseDelivery,
    ScheduleTarget,
    WorkflowActionSpec,
    validate_action_spec,
)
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
    'ActionSpec',
    'ACTION_SPEC_ADAPTER',
    'AgentActionSpec',
    'AlertNotifier',
    'DefaultAdmissionChecker',
    'Clock',
    'BotMessageActionSpec',
    'BoxScriptActionSpec',
    'ErrorBucket',
    'ExecutorRegistry',
    'CronParser',
    'FakeClock',
    'RecursionGuard',
    'PluginHandlerActionSpec',
    'ResponseDelivery',
    'ScheduleManager',
    'ScheduleParser',
    'ScheduleSpec',
    'ScheduleTarget',
    'ScheduledActionExecutor',
    'ScheduledExecutionContext',
    'ScheduledExecutionResult',
    'SchedulerEngine',
    'SystemClock',
    'WheelEntry',
    'WindowedTimingWheel',
    'WorkflowActionSpec',
    'WorkflowScheduleReconciler',
    'validate_action_spec',
    'parse_schedule',
    'preview_next_runs',
]
