"""Dependency inversion interfaces for scheduled actions."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping, Protocol


class ErrorBucket(str, Enum):
    TEMPORARY_UNAVAILABLE = 'temporary_unavailable'
    PERMANENT_INVALID = 'permanent_invalid'
    PERMISSION_DENIED = 'permission_denied'
    DELIVERY_UNKNOWN = 'delivery_unknown'
    SKIPPED = 'skipped'
    temporary_unavailable = TEMPORARY_UNAVAILABLE
    permanent_invalid = PERMANENT_INVALID
    permission_denied = PERMISSION_DENIED
    delivery_unknown = DELIVERY_UNKNOWN
    skipped = SKIPPED


@dataclass(frozen=True, slots=True)
class SchedulePlugin:
    """Host-resolved authority for a plugin-created assignment."""

    owner: str
    sandbox_scope: str | None = None
    delegated_tools: dict[str, str] = field(default_factory=dict)
    installation_uuid: str = ''
    workspace_operations: frozenset[str] = field(default_factory=frozenset, repr=False)


@dataclass(frozen=True, slots=True)
class ScheduledExecutionContext:
    workspace_uuid: str
    task_uuid: str
    run_uuid: str
    occurrence_key: str
    trigger_source: str
    scheduled_for: Any
    attempt: int = 1
    timeout_seconds: int = 300
    origin_schedule_task_uuid: str | None = None
    trigger_depth: int = 0
    action_type: str = ''
    action_spec: Mapping[str, Any] = field(default_factory=dict)
    task_name: str = ''
    timezone: str = 'UTC'
    # Host-stamped creator. Never sourced from the action specification.
    agent_creator: str | None = None

    @property
    def author(self) -> tuple[str, str]:
        """Decode the host stamp only. A caller-supplied action never identifies its author."""
        source, _, value = (self.agent_creator or '').partition(':')
        kind, _, identity = value.partition(':')
        return (kind, identity) if source == 'schedule' and identity else ('', '')

    @property
    def is_member_task(self) -> bool:
        return bool(
            self.action_type in {'agent', 'workflow'}
            and self.author[0] == 'member'
            and self.task_uuid
            and self.run_uuid
            and self.occurrence_key
            and not self.trigger_depth
            and self.trigger_source in {'schedule', 'retry', 'manual'}
        )

    @property
    def is_member_agent_task(self) -> bool:
        return self.action_type == 'agent' and self.is_member_task


MemberSandboxResolver = Callable[[ScheduledExecutionContext, str], Awaitable[str]]


@dataclass(slots=True)
class ScheduledExecutionResult:
    status: str = 'completed'
    error_bucket: ErrorBucket | str | None = None
    status_reason: str | None = None
    result_summary: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    agent_run_id: str | None = None
    monitoring_message_id: str | None = None
    child_targets: list[Mapping[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if isinstance(self.error_bucket, str):
            try:
                self.error_bucket = ErrorBucket(self.error_bucket)
            except ValueError as exc:
                raise ValueError(f'unsupported error bucket: {self.error_bucket}') from exc
        if self.error_bucket is not None and self.status == 'completed':
            self.status = 'skipped' if self.error_bucket == ErrorBucket.SKIPPED else 'failed'

    @property
    def terminal_status(self) -> str:
        return self.status

    @terminal_status.setter
    def terminal_status(self, value: str) -> None:
        self.status = value

    @classmethod
    def success(cls, summary: str | None = None, **kwargs: Any) -> 'ScheduledExecutionResult':
        return cls(status='completed', result_summary=summary, **kwargs)

    @classmethod
    def failure(
        cls, bucket: ErrorBucket | str, *, reason: str | None = None, **kwargs: Any
    ) -> 'ScheduledExecutionResult':
        normalized = ErrorBucket(bucket)
        status = 'skipped' if normalized == ErrorBucket.SKIPPED else 'failed'
        return cls(status=status, error_bucket=normalized, status_reason=reason, **kwargs)


class ScheduledActionExecutor(Protocol):
    async def execute(self, context: ScheduledExecutionContext) -> ScheduledExecutionResult:
        """Execute one claimed occurrence."""


class ExecutorRegistry:
    """Explicit action-type registry with no fallback execution."""

    def __init__(self) -> None:
        self._executors: dict[str, ScheduledActionExecutor | Callable[..., Any]] = {}

    def register(self, action_type: str, executor: ScheduledActionExecutor | Callable[..., Any]) -> None:
        key = action_type.strip()
        if not key:
            raise ValueError('action_type must not be empty')
        if key in self._executors:
            raise ValueError(f'executor already registered for {key!r}')
        self._executors[key] = executor

    def replace(self, action_type: str, executor: ScheduledActionExecutor | Callable[..., Any]) -> None:
        if not action_type.strip():
            raise ValueError('action_type must not be empty')
        self._executors[action_type] = executor

    def unregister(self, action_type: str) -> None:
        self._executors.pop(action_type, None)

    def get(self, action_type: str) -> ScheduledActionExecutor | Callable[..., Any] | None:
        return self._executors.get(action_type)

    def require(self, action_type: str) -> ScheduledActionExecutor | Callable[..., Any]:
        executor = self.get(action_type)
        if executor is None:
            raise LookupError(f'no scheduled executor registered for {action_type!r}')
        return executor

    def __contains__(self, action_type: str) -> bool:
        return action_type in self._executors

    def __iter__(self):
        return iter(self._executors)

    async def execute(self, action_type: str, context: ScheduledExecutionContext) -> ScheduledExecutionResult:
        executor = self.require(action_type)
        method = getattr(executor, 'execute', executor)
        result = method(context)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, ScheduledExecutionResult):
            return result
        if isinstance(result, Mapping):
            return ScheduledExecutionResult(**result)
        raise TypeError('scheduled executor must return ScheduledExecutionResult')


class AdmissionChecker(Protocol):
    def __call__(self, workspace_uuid: str) -> bool | Awaitable[bool]:
        """Return whether this process may claim work for a Workspace."""


class AlertNotifier(Protocol):
    def __call__(self, workspace_uuid: str, event: str, details: Mapping[str, Any]) -> Any:
        """Notify a Workspace about a state transition."""


async def allow_all_admission(_: str) -> bool:
    return True


class DefaultAdmissionChecker:
    """Explicit allow-all admission policy used by single-instance Core."""

    async def __call__(self, workspace_uuid: str) -> bool:
        del workspace_uuid
        return True


class RecursionGuard:
    """Guard schedule mutations and triggers originating from a schedule run."""

    def __init__(self, *, max_depth: int = 2) -> None:
        if max_depth < 0:
            raise ValueError('max_depth must not be negative')
        self.max_depth = max_depth

    def check(
        self,
        *,
        origin_schedule_task_uuid: str | None,
        target_task_uuid: str | None,
        trigger_depth: int,
        explicit_allow: bool = False,
    ) -> bool:
        if origin_schedule_task_uuid is None:
            return True
        if not explicit_allow:
            return False
        if trigger_depth > self.max_depth:
            return False
        if target_task_uuid is not None and origin_schedule_task_uuid == target_task_uuid:
            return False
        return True

    def validate(
        self,
        context: ScheduledExecutionContext,
        target_task_uuid: str | None = None,
        *,
        explicit_allow: bool = False,
    ) -> None:
        if not self.check(
            origin_schedule_task_uuid=context.origin_schedule_task_uuid,
            target_task_uuid=target_task_uuid,
            trigger_depth=context.trigger_depth,
            explicit_allow=explicit_allow,
        ):
            raise PermissionError('recursive scheduled task execution is not allowed')


__all__ = [
    'AdmissionChecker',
    'AlertNotifier',
    'DefaultAdmissionChecker',
    'ErrorBucket',
    'ExecutorRegistry',
    'MemberSandboxResolver',
    'RecursionGuard',
    'ScheduledActionExecutor',
    'ScheduledExecutionContext',
    'ScheduledExecutionResult',
    'allow_all_admission',
]
