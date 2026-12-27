"""Scheduler orchestration built on the timing wheel and repository SPI."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime as dt
import inspect
import logging
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

from .clock import Clock, SystemClock
from .parser import ScheduleSpec
from .spi import (
    ErrorBucket,
    ExecutorRegistry,
    ScheduledExecutionContext,
    ScheduledExecutionResult,
    allow_all_admission,
)
from .wheel import HORIZON_SECONDS, LOADER_INTERVAL_SECONDS, WheelEntry, WindowedTimingWheel


@dataclass(frozen=True, slots=True)
class _RetryEntry:
    workspace_uuid: str
    task_uuid: str
    run_uuid: str
    run: Any = field(default=None, compare=False)
    task: Any = field(default=None, compare=False)


@dataclass(slots=True)
class CircuitBreaker:
    threshold: int = 5
    cooldown_seconds: float = 300.0
    state: str = 'closed'
    consecutive_failures: int = 0
    open_until: dt.datetime | None = None

    def before(self, now: dt.datetime) -> bool:
        if self.state != 'open':
            return True
        if self.open_until is not None and now >= self.open_until:
            self.state = 'half_open'
            return True
        return False

    def record(self, result: ScheduledExecutionResult, now: dt.datetime) -> str | None:
        bucket = result.error_bucket
        if result.status == 'completed' or bucket is None:
            self.state = 'closed'
            self.consecutive_failures = 0
            self.open_until = None
            return None
        if bucket == ErrorBucket.SKIPPED:
            return None
        self.consecutive_failures += 1
        if self.threshold > 0 and self.consecutive_failures >= self.threshold and self.state != 'open':
            self.state = 'open'
            self.open_until = now + dt.timedelta(seconds=self.cooldown_seconds)
            return 'open'
        if self.state == 'half_open':
            self.state = 'open'
            self.open_until = now + dt.timedelta(seconds=self.cooldown_seconds)
            return 'open'
        return None


class SchedulerEngine:
    """Windowed scheduler with bounded claims and graceful drain support.

    The repository and action adapters are deliberately duck-typed.  This
    keeps the kernel independent from storage and product layers while allowing
    the existing repository implementation to be passed directly by the
    composition layer.
    """

    def __init__(
        self,
        repository: Any,
        *,
        clock: Clock | None = None,
        registry: ExecutorRegistry | None = None,
        admission_checker: Callable[[str], bool | Awaitable[bool]] | None = None,
        alert_notifier: Callable[[str, str, Mapping[str, Any]], Any] | None = None,
        run_observer: Callable[..., Any] | None = None,
        max_concurrent_claims: int = 16,
        max_concurrent_executions: int = 64,
        horizon_seconds: float = HORIZON_SECONDS,
        loader_interval_seconds: float = LOADER_INTERVAL_SECONDS,
        startup_timeout_seconds: float = 30.0,
        logger: logging.Logger | None = None,
    ) -> None:
        if max_concurrent_claims < 1:
            raise ValueError('max_concurrent_claims must be positive')
        if max_concurrent_executions < 1:
            raise ValueError('max_concurrent_executions must be positive')
        self.repository = repository
        self.clock = clock or SystemClock()
        self.registry = registry or ExecutorRegistry()
        self.admission_checker = admission_checker or allow_all_admission
        self.alert_notifier = alert_notifier
        # Told about every finished run (product telemetry); must not affect the run.
        self.run_observer = run_observer
        self.horizon_seconds = float(horizon_seconds)
        self.loader_interval_seconds = float(loader_interval_seconds)
        self.startup_timeout_seconds = float(startup_timeout_seconds)
        self.logger = logger or logging.getLogger(__name__)
        self.wheel = WindowedTimingWheel(self.clock, on_rebuild=self._schedule_rebuild)
        self._claim_sem = asyncio.Semaphore(max_concurrent_claims)
        self._exec_sem = asyncio.BoundedSemaphore(max_concurrent_executions)
        self._worker_limit = max_concurrent_claims + max_concurrent_executions
        self._pending: OrderedDict[WheelEntry | _RetryEntry, None] = OrderedDict()
        self._retry_timers: dict[str, asyncio.TimerHandle] = {}
        self._in_flight: set[asyncio.Task[Any]] = set()
        # run_uuid -> executing action, so a user cancel can stop the work itself.
        self._running_actions: dict[str, asyncio.Future[Any]] = {}
        self._user_cancelled: set[str] = set()
        self._loop_task: asyncio.Task[Any] | None = None
        self._rebuild_task: asyncio.Task[Any] | None = None
        self._ready = asyncio.Event()
        self._started = False
        self._stopping = False
        self._shutdown = False
        if callable(getattr(repository, 'register_after_commit', None)):
            repository.register_after_commit(self.on_task_changed)

    @property
    def scheduler_mgr(self) -> 'SchedulerEngine':
        return self

    def _schedule_rebuild(self) -> None:
        if self._stopping or self._rebuild_task is not None and not self._rebuild_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._rebuild_task = loop.create_task(self._rebuild_horizon(), name='scheduler-horizon-rebuild')

    async def _rebuild_horizon(self) -> None:
        try:
            await self.load_horizon()
        except Exception:
            self.logger.warning('scheduler horizon rebuild failed', exc_info=True)

    async def set_ready(self) -> None:
        self._ready.set()

    async def wait_ready(self, timeout: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout if timeout is not None else self.startup_timeout_seconds)
        except asyncio.TimeoutError:
            self._ready.set()
            return False
        return True

    @staticmethod
    def _value(task: Any, name: str, default: Any = None) -> Any:
        if isinstance(task, Mapping):
            return task.get(name, default)
        return getattr(task, name, default)

    async def on_task_changed(self, task: Any) -> None:
        if task is None:
            return
        due = self._value(task, 'next_run_at')
        enabled = self._value(task, 'enabled', True)
        status = self._value(task, 'status', 'active')
        paused = self._value(task, 'manual_paused', False)
        task_uuid = self._value(task, 'uuid', self._value(task, 'task_uuid'))
        if not task_uuid:
            return
        if due is None or not enabled or status != 'active' or paused:
            self.wheel.remove(task_uuid)
            return
        if getattr(due, 'tzinfo', None) is not None:
            due = due.astimezone(dt.timezone.utc).replace(tzinfo=None)
        if due > self.clock.utc_now() + dt.timedelta(seconds=self.horizon_seconds):
            self.wheel.remove(task_uuid)
            return
        self.wheel.upsert(
            WheelEntry(
                task_uuid=task_uuid,
                workspace_uuid=self._value(task, 'workspace_uuid', ''),
                due_utc=due,
                schedule_version=int(self._value(task, 'schedule_version', 1)),
            )
        )

    async def load_horizon(self) -> int:
        scan = getattr(self.repository, 'horizon_scan', None)
        if not callable(scan):
            return 0
        horizon = self.clock.utc_now() + dt.timedelta(seconds=self.horizon_seconds)
        rows = scan(horizon)
        if inspect.isawaitable(rows):
            rows = await rows
        loaded = 0
        for row in rows or []:
            await self.on_task_changed(row)
            loaded += 1
        list_retries = getattr(self.repository, 'list_due_retries', None)
        if callable(list_retries):
            retries = await list_retries(self.clock.utc_now())
            self._dispatch(_RetryEntry(*row) for row in retries)
        self.wheel.rebuild_requested = False
        return loaded

    async def start(self, *, wait_for_ready: bool = True) -> None:
        if self._started:
            return
        self._started = True
        self._stopping = False
        self._loop_task = asyncio.create_task(self._run_loop(), name='scheduled-task-engine')

    async def _run_loop(self) -> None:
        await self.wait_ready()
        next_loader = self.clock.monotonic()
        backoff = 1
        while not self._stopping:
            try:
                now_mono = self.clock.monotonic()
                if now_mono >= next_loader:
                    await self.load_horizon()
                    next_loader = now_mono + self.loader_interval_seconds
                await self.tick_once()
            except Exception:
                self.logger.warning('scheduler tick failed', extra={'backoff_seconds': backoff}, exc_info=True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5)
            else:
                backoff = 1
                await asyncio.sleep(min(1.0, self.loader_interval_seconds))

    async def tick_once(self) -> list[asyncio.Task[Any]]:
        """Return worker handles covering this tick's due entries."""
        return self._dispatch(self.wheel.advance())

    def _dispatch(self, entries: Iterable[WheelEntry | _RetryEntry]) -> list[asyncio.Task[Any]]:
        if self._stopping:
            return []
        self._pending.update((entry, None) for entry in entries)
        if not self._pending:
            return []
        # Keep overflow as entry data. Workers drain it without blocking wheel ticks or horizon reloads.
        started = []
        while self._pending and len(self._in_flight) < self._worker_limit:
            entry, _ = self._pending.popitem(last=False)
            worker = asyncio.create_task(self._drain_entries(entry), name=f'scheduled-claim-{entry.task_uuid}')
            self._in_flight.add(worker)
            # A caller can cancel the handle before the worker enters its finally block.
            worker.add_done_callback(self._in_flight.discard)
            started.append(worker)
        return list(self._in_flight) if self._pending else started

    async def _drain_entries(self, entry: WheelEntry | _RetryEntry) -> ScheduledExecutionResult | None:
        try:
            while True:
                result = None
                try:
                    if isinstance(entry, _RetryEntry):
                        result = await self._execute_retry(entry)
                    else:
                        result = await self._claim_and_execute(entry)
                except Exception:
                    self.logger.exception('scheduled dispatch failed', extra={'task_uuid': entry.task_uuid})
                if self._stopping or not self._pending:
                    return result
                entry, _ = self._pending.popitem(last=False)
        finally:
            self._in_flight.discard(asyncio.current_task())

    async def _admitted(self, workspace_uuid: str) -> bool:
        result = self.admission_checker(workspace_uuid)
        return bool(await result) if inspect.isawaitable(result) else bool(result)

    async def _claim_and_execute(self, entry: WheelEntry) -> ScheduledExecutionResult | None:
        if self._stopping or not await self._admitted(entry.workspace_uuid):
            return None
        claim = getattr(self.repository, 'claim_due', None)
        if not callable(claim):
            return None
        task = getattr(self.repository, 'get_task', None)
        task_record = task(entry.workspace_uuid, entry.task_uuid) if callable(task) else None
        if inspect.isawaitable(task_record):
            task_record = await task_record
        next_run_at = self._next_run_at(task_record, entry.due_utc, self.clock.utc_now())
        async with self._claim_sem:
            try:
                run = claim(
                    entry.workspace_uuid,
                    entry.task_uuid,
                    entry.schedule_version,
                    entry.due_utc,
                    now=self.clock.utc_now(),
                    misfire_grace_seconds=60,
                    next_run_at=next_run_at,
                )
            except TypeError as exc:
                if 'next_run_at' not in str(exc) and 'misfire_grace_seconds' not in str(exc):
                    raise
                kwargs = {'now': self.clock.utc_now()}
                if 'misfire_grace_seconds' not in str(exc):
                    kwargs['misfire_grace_seconds'] = 60
                run = claim(entry.workspace_uuid, entry.task_uuid, entry.schedule_version, entry.due_utc, **kwargs)
            if inspect.isawaitable(run):
                run = await run
        if run is None:
            return None
        if self._value(run, 'status') != 'running':
            # Skipped or misfired at claim time: no action ran.
            if self._value(run, 'status') in {'skipped', 'misfired'}:
                self._observe(task_record, run, self._value(run, 'status'), self._value(run, 'status_reason'))
            return None
        return await self.execute_run(run, task_record)

    async def execute_run(self, run: Any, task: Any = None) -> ScheduledExecutionResult:
        async with contextlib.AsyncExitStack() as slots:
            return await self._execute_run(run, task, slots)

    async def _interrupt(self, run: Any, task: Any) -> None:
        result = ScheduledExecutionResult(
            status='interrupted',
            error_bucket=ErrorBucket.DELIVERY_UNKNOWN,
            status_reason='host_shutdown',
            error_code='interrupted',
        )
        workspace_uuid = self._value(run, 'workspace_uuid', self._value(task, 'workspace_uuid', ''))
        await asyncio.shield(self._complete(workspace_uuid, run, result, task=task))

    def _observe(
        self,
        task: Any,
        run: Any,
        status: str,
        reason: str | None,
        *,
        seconds: float | None = None,
        circuit_opened: bool = False,
    ) -> None:
        if self.run_observer is None:
            return
        try:
            self.run_observer(task, run, status, reason, seconds=seconds, circuit_opened=circuit_opened)
        except Exception:
            self.logger.debug('scheduled run observer failed', exc_info=True)

    def _next_run_at(self, task: Any, due: dt.datetime, now: dt.datetime) -> dt.datetime | None:
        if task is None:
            return None
        if self._value(task, 'remaining_runs') is not None and int(self._value(task, 'remaining_runs')) <= 1:
            return None
        schedule_type = self._value(task, 'schedule_type')
        try:
            spec = ScheduleSpec(
                schedule_type=schedule_type,
                cron_expression=self._value(task, 'cron_expression'),
                interval_seconds=self._value(task, 'interval_seconds'),
                run_at=self._value(task, 'run_at'),
                timezone=self._value(task, 'timezone', 'UTC'),
                task_uuid=self._value(task, 'uuid'),
                jitter_seconds=int(self._value(task, 'jitter_seconds', 0) or 0),
                remaining_runs=self._value(task, 'remaining_runs'),
                misfire_policy=self._value(task, 'misfire_policy', 'skip'),
                timeout_seconds=int(self._value(task, 'timeout_seconds', 300) or 300),
                retry_policy=self._value(task, 'retry_policy_json', {}) or {},
            )
            cursor = due
            next_due = spec.next_run(cursor)
            if next_due is not None and next_due <= now:
                if schedule_type == 'interval' and spec.interval_seconds:
                    periods = int((now - due).total_seconds() // spec.interval_seconds) + 1
                    next_due = due + dt.timedelta(seconds=periods * spec.interval_seconds)
                else:
                    next_due = spec.next_run(now)
            return next_due
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None

    async def _run_action(self, action_type: str, context: ScheduledExecutionContext) -> ScheduledExecutionResult:
        # Entered inside the action's own task: a persistence scope belongs to the task that opened it.
        scope = getattr(self.repository, 'execution_scope', None)
        async with scope(context.workspace_uuid) if callable(scope) else contextlib.nullcontext():
            # A claim can be cancelled before the local action is registered.
            # Re-read after acquiring the slot, inside the cancellable action.
            get_run = getattr(self.repository, 'get_run', None)
            if callable(get_run) and context.run_uuid:
                current = get_run(context.workspace_uuid, context.task_uuid, context.run_uuid)
                if inspect.isawaitable(current):
                    current = await current
                status = self._value(current, 'status')
                if status == 'cancelled':
                    return ScheduledExecutionResult(
                        status='cancelled', status_reason=self._value(current, 'status_reason')
                    )
                if status != 'running':
                    return ScheduledExecutionResult(status='skipped', status_reason='claim_not_running')
            return await self.registry.execute(action_type, context)

    async def _execute_run(self, run: Any, task: Any, slots: contextlib.AsyncExitStack) -> ScheduledExecutionResult:
        workspace_uuid = self._value(run, 'workspace_uuid', self._value(task, 'workspace_uuid', ''))
        task_uuid = self._value(run, 'task_uuid', self._value(task, 'uuid', ''))
        action_type = self._value(task, 'action_type', '')
        action_spec = self._value(task, 'action_spec_json', {}) or {}
        context = ScheduledExecutionContext(
            workspace_uuid=workspace_uuid,
            task_uuid=task_uuid,
            run_uuid=self._value(run, 'uuid', ''),
            occurrence_key=self._value(run, 'occurrence_key', ''),
            trigger_source=self._value(run, 'trigger_source', 'schedule'),
            scheduled_for=self._value(run, 'scheduled_for'),
            attempt=int(self._value(run, 'attempt', 1)),
            timeout_seconds=int(self._value(task, 'timeout_seconds', 300)),
            origin_schedule_task_uuid=self._value(run, 'origin_schedule_task_uuid'),
            trigger_depth=int(self._value(run, 'trigger_depth', 0) or 0),
            action_type=action_type,
            action_spec=action_spec,
            agent_creator=(
                self._value(task, 'created_by')
                if action_type in {'agent', 'workflow'} and self._value(task, 'owner_type') == 'user'
                else None
            ),
            task_name=str(self._value(task, 'name', '') or ''),
            timezone=str(self._value(task, 'timezone', 'UTC') or 'UTC'),
        )
        run_uuid = context.run_uuid
        started = asyncio.get_running_loop().time()

        async def execute_action():
            # Queued claims are cancellable. The timeout starts when the action gets its slot.
            await slots.enter_async_context(self._exec_sem)
            return await asyncio.wait_for(self._run_action(action_type, context), timeout=context.timeout_seconds)

        action = asyncio.create_task(execute_action())
        if run_uuid:
            self._running_actions[run_uuid] = action
        try:
            result = await action
        except asyncio.CancelledError:
            current = asyncio.current_task()
            outer_cancelled = current is not None and current.cancelling() > 0
            if run_uuid in self._user_cancelled and not outer_cancelled:
                # The run row is already ``cancelled``; only stop here.
                self._observe(
                    task, run, 'cancelled', 'user_cancelled', seconds=asyncio.get_running_loop().time() - started
                )
                return ScheduledExecutionResult(status='cancelled', status_reason='user_cancelled')
            await self._interrupt(run, task)
            raise
        except asyncio.TimeoutError:
            result = ScheduledExecutionResult.failure(
                ErrorBucket.DELIVERY_UNKNOWN, reason='timeout', error_code='timeout'
            )
        except LookupError as exc:
            result = ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='executor_unavailable', error_message=str(exc)
            )
        except Exception as exc:
            self.logger.exception('scheduled action failed')
            result = ScheduledExecutionResult.failure(
                ErrorBucket.TEMPORARY_UNAVAILABLE, reason='executor_error', error_message=str(exc)
            )
        finally:
            if run_uuid:
                self._running_actions.pop(run_uuid, None)
                self._user_cancelled.discard(run_uuid)
        if await self._complete(
            workspace_uuid, run, result, task=task, seconds=asyncio.get_running_loop().time() - started
        ):
            await self._maybe_retry(task, run, result)
        return result

    def cancel_run(self, run_uuid: str) -> bool:
        """Stop the in-process action of a run the repository already cancelled."""
        action = self._running_actions.get(run_uuid)
        if action is None or action.done():
            return False
        self._user_cancelled.add(run_uuid)
        action.cancel()
        return True

    def start_run(self, run: Any, task: Any = None) -> asyncio.Task[Any]:
        """Execute an already-claimed run in the background (manual triggers)."""
        # A fresh context: the caller is usually an HTTP request whose scoped
        # persistence boundary must not leak into work that outlives it.
        worker = asyncio.create_task(
            self.execute_run(run, task),
            name=f'scheduled-run-{self._value(run, "uuid", "")}',
            context=contextvars.Context(),
        )
        self._in_flight.add(worker)
        worker.add_done_callback(self._in_flight.discard)
        return worker

    async def _complete(
        self,
        workspace_uuid: str,
        run: Any,
        result: ScheduledExecutionResult,
        *,
        task: Any = None,
        seconds: float | None = None,
    ) -> bool:
        """Persist the outcome; False when the run had already left ``running``."""
        complete = getattr(self.repository, 'complete_run', None)
        if not callable(complete):
            return True
        status = (
            result.status
            if result.status in {'completed', 'failed', 'skipped', 'interrupted', 'cancelled'}
            else 'failed'
        )
        outcome = complete(
            workspace_uuid,
            self._value(run, 'uuid', ''),
            status,
            error_bucket=result.error_bucket.value if result.error_bucket else None,
            status_reason=result.status_reason,
            result_summary=result.result_summary,
            agent_run_id=result.agent_run_id,
            error_code=result.error_code,
            error_message=result.error_message,
            finished_at=self.clock.utc_now(),
        )
        if inspect.isawaitable(outcome):
            outcome = await outcome
        circuit_opened = self._value(outcome, '_circuit_opened', self._value(outcome, 'circuit_opened', False))
        if circuit_opened and self.alert_notifier is not None:
            details = {'run_uuid': self._value(run, 'uuid', ''), 'status_reason': result.status_reason}
            notified = self.alert_notifier(workspace_uuid, 'circuit_open', details)
            if inspect.isawaitable(notified):
                await notified
        applied = bool(self._value(outcome, '_completion_applied', True))
        if applied:
            self._observe(task, run, status, result.status_reason, seconds=seconds, circuit_opened=bool(circuit_opened))
        return applied

    async def _maybe_retry(self, task: Any, run: Any, result: ScheduledExecutionResult) -> None:
        if task is None or result.error_bucket != ErrorBucket.TEMPORARY_UNAVAILABLE:
            return
        policy = self._value(task, 'retry_policy_json', {}) or {}
        max_attempts = min(int(policy.get('max_attempts', 0)), 3)
        attempt = int(self._value(run, 'attempt', 1))
        if attempt >= max_attempts:
            return
        backoff = float(policy.get('backoff_seconds', 2))
        delay = backoff * (2 ** max(attempt - 1, 0))
        next_attempt = attempt + 1
        workspace_uuid = self._value(task, 'workspace_uuid', '')
        task_uuid = self._value(task, 'uuid', '')
        occurrence = self._value(run, 'occurrence_key', '')
        schedule_retry = getattr(self.repository, 'schedule_retry', None)
        if not callable(schedule_retry):
            return
        outcome = schedule_retry(
            workspace_uuid,
            task_uuid,
            scheduled_for=self.clock.utc_now() + dt.timedelta(seconds=delay),
            attempt=next_attempt,
            occurrence_key=f'{occurrence}:retry:{next_attempt}',
            trigger_source='retry',
        )
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if outcome is None or self._stopping:
            return
        entry = _RetryEntry(workspace_uuid, task_uuid, self._value(outcome, 'uuid'), outcome, task)
        if delay <= 0:
            self._dispatch([entry])
        elif entry.run_uuid not in self._retry_timers:
            self._retry_timers[entry.run_uuid] = asyncio.get_running_loop().call_later(delay, self._retry_ready, entry)

    def _retry_ready(self, entry: _RetryEntry) -> None:
        self._retry_timers.pop(entry.run_uuid, None)
        self._dispatch([entry])

    async def _execute_retry(self, entry: _RetryEntry) -> ScheduledExecutionResult | None:
        if not await self._admitted(entry.workspace_uuid):
            return None
        run = entry.run
        claim_retry = getattr(self.repository, 'claim_retry', None)
        if callable(claim_retry):
            async with self._claim_sem:
                run = claim_retry(entry.workspace_uuid, entry.run_uuid)
                if inspect.isawaitable(run):
                    run = await run
            if run is None or self._value(run, 'status') != 'running':
                return None
        elif run is None or self._value(run, 'status') not in {'running', 'retry_scheduled', None}:
            return None
        # Re-read after the claim: the retry must run the task as it is now
        # (edited action, timeout, retry policy), not the snapshot of the failure.
        get_task = getattr(self.repository, 'get_task', None)
        task = get_task(entry.workspace_uuid, entry.task_uuid) if callable(get_task) else None
        if inspect.isawaitable(task):
            task = await task
        if task is None:
            task = entry.task
        if task is None:
            return None
        return await self.execute_run(run, task)

    async def shutdown(self, drain_timeout: float = 10.0) -> None:
        if self._shutdown:
            return
        self._stopping = True
        background = [task for task in (self._loop_task, self._rebuild_task) if task is not None]
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        for timer in self._retry_timers.values():
            timer.cancel()
        self._retry_timers.clear()
        self._pending.clear()
        pending = list(self._in_flight)
        if pending:
            done, still_running = await asyncio.wait(pending, timeout=max(0.0, drain_timeout))
            del done
            for task in still_running:
                task.cancel()
            if still_running:
                await asyncio.gather(*still_running, return_exceptions=True)
        self._in_flight.clear()
        self.wheel.clear()
        self._shutdown = True


ScheduleManager = SchedulerEngine

__all__ = ['CircuitBreaker', 'ScheduleManager', 'SchedulerEngine']
