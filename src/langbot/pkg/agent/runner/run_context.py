"""Query-scoped Host state for a single run, including runs with no sandbox."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from ...api.context import ExecutionContext
from ...i18n import t
from .errors import RunValidationError
from .run_inputs import RunInputs

if TYPE_CHECKING:
    from ...box.binding import BoxContext
    from .output_files import RunOutputs


def _new_inputs() -> RunInputs:
    return RunInputs(_owns_inputs)


def _owns_inputs(inputs, query, run_id):
    """Directly registered sessions can claim their run on the first read."""
    run = run_context(query)
    if run.inputs is not inputs or run.phase is not RunPhase.ACTIVE:
        return False
    if run.run_id is None:
        run.run_id = run_id
    return run.run_id == run_id


class RunPhase(Enum):
    PREPARING = 'preparing'
    ACTIVE = 'active'
    CLOSING = 'closing'
    CLOSED = 'closed'


@dataclass(slots=True, eq=False)
class RunContext:
    """One Host invocation owns its input sources, budgets and registered outputs.

    A pipeline Query is reusable. Only the current invocation is attached to it.
    Assistant tools use this context directly without granting Runner permissions.
    """

    run_id: str | None = None
    execution_context: ExecutionContext | None = field(default=None, repr=False)
    inputs: RunInputs = field(default_factory=_new_inputs, repr=False)
    outputs: RunOutputs | None = field(default=None, repr=False)
    mcp_sessions: list | None = field(default=None, repr=False)
    box: BoxContext | None = field(default=None, repr=False)
    box_setup: Callable[[BoxContext], Awaitable[None]] | None = field(default=None, repr=False)
    _private_workspace: bool = field(default=False, init=False, repr=False)
    phase: RunPhase = field(default=RunPhase.ACTIVE, init=False)
    variables: dict = field(default_factory=dict, repr=False)

    @classmethod
    def start(
        cls, query, run_id: str | None, context: ExecutionContext, *, box: BoxContext | None = None
    ) -> RunContext:
        previous = getattr(query, '_run_context', None)
        if isinstance(previous, cls) and (
            previous.phase is RunPhase.PREPARING
            or (previous.run_id is not None and previous.phase is not RunPhase.CLOSED)
        ):
            raise RunValidationError('Query already has an active run')
        if isinstance(previous, cls) and previous.phase is not RunPhase.CLOSED:
            previous.release()
        run = cls(run_id=run_id, execution_context=context, box=box)
        if run_id is None:
            run.phase = RunPhase.PREPARING
        object.__setattr__(query, '_run_context', run)
        return run

    def activate(self, run_id: str, *, private_workspace: bool = False) -> None:
        if not run_id or self.phase is not RunPhase.PREPARING:
            raise RunValidationError('Cannot activate this run')
        if private_workspace and self.box is not None:
            self.box.isolate(self.execution_context, run_id)
        self._private_workspace = private_workspace
        self.run_id = run_id
        self.phase = RunPhase.ACTIVE

    def ensure_box(self) -> BoxContext:
        """Attach a single optional sandbox to this live run, never during cleanup."""
        self.require_open()
        if self.box is None:
            from ...box.binding import BoxContext

            box = BoxContext()
            if self._private_workspace:
                box.isolate(self.execution_context, self.run_id)
            self.box = box
        return self.box

    @property
    def query_id(self) -> str | None:
        return self.run_id

    @property
    def query_uuid(self) -> str | None:
        return self.run_id

    @property
    def closing(self) -> bool:
        return self.phase in (RunPhase.CLOSING, RunPhase.CLOSED)

    def require_open(self, run_id: str | None = None) -> None:
        if self.phase is not RunPhase.ACTIVE or (
            run_id is not None and self.run_id is not None and self.run_id != run_id
        ):
            raise RunValidationError(t('Run file access has ended.'))

    def require_outputs(self, run_id: str | None = None) -> RunOutputs:
        """The invocation is the sole owner, including before and after Box binding."""
        self.require_open()
        outputs = self.outputs
        if outputs is None:
            raise RunValidationError('No output files are registered for this run')
        if outputs.closed:
            raise RunValidationError(t('Run file access has ended.'))
        if any(owner is not None and owner != outputs.run_id for owner in (run_id, self.run_id)):
            raise RunValidationError('Output file does not belong to this run')
        return outputs

    def close(self) -> None:
        """Fence all callers before waiting for command, output or recovery locks."""
        if self.closing:
            return
        self.phase = RunPhase.CLOSING
        self.box_setup = None
        if self.box is not None:
            self.box.receipts.clear()
        self.inputs.close()
        if self.outputs is not None:
            self.outputs.closed = True

    async def finish(self, service) -> None:
        """End only the workspace owned by this invocation, even on cancellation."""
        self.close()
        try:
            if self.box is not None:
                await self.box.finish(service, self.execution_context)
        finally:
            self.release()

    def release(self) -> None:
        """Keep a closed marker on the Query, without handles or provider credentials."""
        self.close()
        if self.box is not None:
            self.box.release()
            self.box = None
        self.outputs = None
        self.mcp_sessions = None
        self.phase = RunPhase.CLOSED


def run_context(query) -> RunContext:
    """Resolve the single invocation of a Query. Resource-only calls have no owner."""
    if isinstance(query, RunContext):
        return query
    if query is None:
        return RunContext()
    run = getattr(query, '_run_context', None)
    execution = getattr(query, '_execution_context', None)
    if not isinstance(run, RunContext):
        run = RunContext(execution_context=execution)
        object.__setattr__(query, '_run_context', run)
    elif run.execution_context is None:
        run.execution_context = execution
    elif execution is not None and execution != run.execution_context:
        raise RunValidationError('Run no longer belongs to the active execution context')
    return run
