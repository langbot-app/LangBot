"""Core identities for a Box invocation. No Runner-supplied ownership or provider secrets."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Literal

from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError

from ..api.context import ExecutionContext
from ..entity.box_session_id import matches_logical_id
from ..entity.shared_sandbox import SharedSandbox
from ..i18n import t
from ..api.http.service.tenant import require_workspace_uuid

if TYPE_CHECKING:
    from langbot_plugin.api.entities.builtin.runner.box import RunBoxFiles

    from ..agent.runner.run_inputs import RunInputs
    from ..agent.runner.output_files import RunOutputs
    from .agent_workspace import AgentWorkspaceTurn
    from .managed_turn import ManagedBoxTurn


@dataclass(frozen=True, slots=True)
class BoxScope:
    """Placement and owner fixed by Core, independently of the Runner's choice of reuse key."""

    workspace_uuid: str
    instance_uuid: str | None
    placement_generation: int | None
    kind: Literal['runner', 'workflow', 'scheduled', 'agent', 'assistant']
    owner: str | None

    @classmethod
    def for_script(cls, context: ExecutionContext, task_uuid: str) -> BoxScope:
        return cls(
            require_workspace_uuid(context),
            context.instance_uuid,
            context.placement_generation,
            'scheduled',
            f'scheduled-{task_uuid}',
        )

    def logical_id(self, reuse_key: str = '', *, managed: bool = False) -> str:
        """Preserve existing IDs. Backend and limit revisions are added by policy."""
        if self.owner is not None:
            return self.owner
        if not reuse_key:
            raise BoxValidationError('A reusable Box requires a key')
        if managed and reuse_key == 'global':
            return 'global'
        return 'runner-' + hashlib.sha256(reuse_key.encode()).hexdigest()

    @classmethod
    def for_run(cls, context, query, shared) -> BoxScope:
        state = run_context(query)
        agent = state.agent_turn
        if shared is not None:
            kind = 'workflow' if shared.scope.startswith('workflow-') else 'scheduled'
            owner = shared.scope
        elif agent is not None:
            kind, owner = 'agent', agent.name
        elif state.assistant:
            kind, owner = 'assistant', 'assistant'
        else:
            kind, owner = 'runner', None
        return cls(
            require_workspace_uuid(context),
            getattr(context, 'instance_uuid', None),
            getattr(context, 'placement_generation', None),
            kind,
            owner,
        )


@dataclass(frozen=True, slots=True)
class SessionHandle:
    """A specific incarnation. The logical session ID alone is reusable."""

    scope: BoxScope
    session_id: str
    generation: str
    backend: str | None
    config_revision: int | None

    def matches_logical_id(self, logical_id: str) -> bool:
        return matches_logical_id(self.session_id, logical_id)

    @classmethod
    def from_session(cls, scope: BoxScope, item: dict) -> SessionHandle:
        generation = item.get('session_generation')
        if not isinstance(generation, str) or not generation.strip():
            raise BoxValidationError(
                'Box Runtime does not expose session generations; upgrade Core and Box Runtime together'
            )
        return cls(scope, item['session_id'], generation, item.get('backend_name'), item.get('sandbox_config_revision'))


@dataclass
class RunBoxBinding:
    run_id: str
    handle: SessionHandle
    spec: dict = field(repr=False)
    io_scope: str
    imported: dict = field(default_factory=dict)
    import_scopes: set[str] = field(default_factory=set)
    timed_out_reset: bool = False
    recovery_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timeout_recovery_supported: bool = False
    needs_file_cleanup: bool = True
    recovered_generations: dict[str, str] = field(default_factory=dict)
    imported_generation: str | None = None
    pending_inputs: dict[str, dict] = field(default_factory=dict)
    input_digests: dict[str, str] = field(default_factory=dict)
    retains_workspace_on_timeout: bool | None = None
    use_planned_files: bool = False
    outbox_generation: str | None = None

    @property
    def session_id(self):
        return self.handle.session_id

    @property
    def session_generation(self):
        return self.handle.generation

    @property
    def scope(self):
        return self.handle.scope

    @property
    def backend_name(self):
        return self.handle.backend

    @property
    def sandbox_config_revision(self):
        return self.handle.config_revision

    @property
    def needs_recovery(self) -> bool:
        return bool(self.session_generation and (self.timed_out_reset or self.pending_inputs))

    def input_scope(self, key: str) -> str:
        return input_scope(self.io_scope, key)

    def is_timeout_recovery_ancestor(self, older: str, newer: str) -> bool:
        """Follow only validated timeout successors recorded on this binding."""
        seen = set()
        while older in self.recovered_generations and older not in seen:
            seen.add(older)
            older = self.recovered_generations[older]
            if older == newer:
                return newer not in seen
        return False


def input_scope(io_scope: str, key: str) -> str:
    return f'{io_scope}-{hashlib.sha256(key.encode()).hexdigest()}'


def binding_for(query, *, allow_closed=False) -> RunBoxBinding:
    state = run_context(query)
    binding = state.binding
    if not allow_closed:
        state.require_open(getattr(binding, 'run_id', None))
    if not isinstance(binding, RunBoxBinding):
        raise BoxValidationError('Runner must bind a Box before using sandbox tools or files')
    return binding


def _new_inputs() -> RunInputs:
    # The Runner package imports Box services during initialization.
    from ..agent.runner.run_inputs import RunInputs

    return RunInputs(_owns_inputs)


def _owns_inputs(inputs, query, run_id):
    """A directly registered session may claim a run before Box acquisition."""
    run = run_context(query)
    if run.inputs is not inputs or run.phase is not BoxRunPhase.ACTIVE:
        return False
    if run.run_id is None:
        run.run_id = run_id
    return run.run_id == run_id


class BoxRunPhase(Enum):
    PREPARING = 'preparing'
    ACTIVE = 'active'
    CLOSING = 'closing'
    CLOSED = 'closed'


@dataclass(slots=True, eq=False)
class BoxRunContext:
    """Host-owned state of one invocation, shared by its Box and output APIs.

    A pipeline Query is reusable. Only the current invocation is attached to it.
    Assistant tools use this context directly without granting Runner permissions.
    """

    run_id: str | None = None
    execution_context: ExecutionContext | None = field(default=None, repr=False)
    backend: str | None = None
    e2b_config: dict | None = field(default=None, repr=False)
    limits: dict | None = field(default=None, repr=False)
    shared: SharedSandbox | str | None = None
    mcp_sessions: dict | None = field(default=None, repr=False)
    assistant: bool = False
    managed_assistant: bool = False
    agent_turn: AgentWorkspaceTurn | None = field(default=None, repr=False)
    managed_turn: ManagedBoxTurn | None = field(default=None, repr=False)
    receipts: dict[str, SessionHandle] = field(default_factory=dict, repr=False)
    binding: RunBoxBinding | None = field(default=None, repr=False)
    file_plan: RunBoxFiles | None = field(default=None, repr=False)
    inputs: RunInputs = field(default_factory=_new_inputs, repr=False)
    outputs: RunOutputs | None = field(default=None, repr=False)
    binding_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    phase: BoxRunPhase = field(default=BoxRunPhase.ACTIVE, init=False)
    variables: dict = field(default_factory=dict, repr=False)

    @classmethod
    def start(cls, query, run_id: str | None, context: ExecutionContext, adapter: dict) -> BoxRunContext:
        previous = getattr(query, '_box_run', None)
        if isinstance(previous, cls) and (
            previous.phase is BoxRunPhase.PREPARING
            or (previous.run_id is not None and previous.phase is not BoxRunPhase.CLOSED)
        ):
            raise BoxValidationError('Query already has an active Box run')
        if isinstance(previous, cls) and previous.phase is not BoxRunPhase.CLOSED:
            previous.release()
        run = cls(
            run_id=run_id,
            execution_context=context,
            backend=adapter.get('_sandbox_backend'),
            e2b_config=adapter.get('_sandbox_e2b_config', {}),
            limits=adapter.get('_sandbox_limits', {}),
            shared=adapter.get('_sandbox_scope'),
            mcp_sessions=adapter.get('_sandbox_mcp_sessions'),
        )
        if run_id is None:
            run.phase = BoxRunPhase.PREPARING
        object.__setattr__(query, '_box_run', run)
        return run

    def activate(self, run_id: str, *, private_workspace: bool = False) -> None:
        if not run_id or self.phase is not BoxRunPhase.PREPARING:
            raise BoxValidationError('Cannot activate this Box run')
        if private_workspace:
            if self.shared is not None:
                raise BoxValidationError('A private run cannot share a workspace')
            self.shared = SharedSandbox.for_run(self.execution_context.workspace_uuid, run_id)
        self.run_id = run_id
        self.phase = BoxRunPhase.ACTIVE

    @property
    def query_id(self) -> str | None:
        return self.run_id

    @property
    def query_uuid(self) -> str | None:
        return self.run_id

    @property
    def turn(self):
        return self.agent_turn or self.managed_turn

    @property
    def closing(self) -> bool:
        return self.phase in (BoxRunPhase.CLOSING, BoxRunPhase.CLOSED)

    def require_open(self, run_id: str | None = None) -> None:
        if self.phase is not BoxRunPhase.ACTIVE or (
            run_id is not None and self.run_id is not None and self.run_id != run_id
        ):
            raise BoxValidationError(t('Run file access has ended.'))

    def require_outputs(self, run_id: str | None = None) -> RunOutputs:
        """The invocation is the sole owner, including before and after Box binding."""
        self.require_open()
        outputs = self.outputs
        if outputs is None:
            raise BoxValidationError('No output files are registered for this run')
        if outputs.closed:
            raise BoxValidationError(t('Run file access has ended.'))
        if any(owner is not None and owner != outputs.run_id for owner in (run_id, self.run_id)):
            raise BoxValidationError('Output file does not belong to this run')
        return outputs

    def close(self) -> None:
        """Fence all callers before waiting for command, output or recovery locks."""
        if self.closing:
            return
        self.phase = BoxRunPhase.CLOSING
        self.receipts.clear()
        self.inputs.close()
        if self.outputs is not None:
            self.outputs.closed = True

    async def finish(self, service) -> None:
        """End only the workspace owned by this invocation, even on cancellation."""
        self.close()
        try:
            if isinstance(self.shared, SharedSandbox) and self.shared.owner == 'run' and self.shared.receipt:
                await service.release_ephemeral_sandbox(self.execution_context, self.shared)
        finally:
            self.release()

    def release(self) -> None:
        """Keep a closed marker on the Query, without handles or provider credentials."""
        self.close()
        self.binding = None
        self.file_plan = None
        self.outputs = None
        self.agent_turn = None
        self.managed_turn = None
        self.mcp_sessions = None
        self.e2b_config = None
        self.phase = BoxRunPhase.CLOSED


def run_context(query) -> BoxRunContext:
    """Resolve the only Box state on a Query. Resource-only calls have no owner."""
    if isinstance(query, BoxRunContext):
        return query
    if query is None:
        return BoxRunContext()
    run = getattr(query, '_box_run', None)
    execution = getattr(query, '_execution_context', None)
    if not isinstance(run, BoxRunContext):
        run = BoxRunContext(execution_context=execution)
        object.__setattr__(query, '_box_run', run)
    elif run.execution_context is None:
        run.execution_context = execution
    elif execution is not None and execution != run.execution_context:
        raise BoxValidationError('Box operation no longer belongs to the active execution context')
    return run


def execution_context_for(query) -> ExecutionContext:
    attached_context = run_context(query).execution_context
    if isinstance(attached_context, ExecutionContext):
        return attached_context
    return ExecutionContext(
        instance_uuid=str(getattr(query, 'instance_uuid', '') or ''),
        workspace_uuid=str(getattr(query, 'workspace_uuid', '') or ''),
        placement_generation=getattr(query, 'placement_generation', 0) or 0,
        bot_uuid=getattr(query, 'bot_uuid', None),
        pipeline_uuid=getattr(query, 'pipeline_uuid', None),
        query_uuid=getattr(query, 'query_uuid', None),
        entitlement_revision=getattr(query, 'entitlement_revision', 0),
    )


class BoxRunGuard:
    """Revalidate the captured run across asynchronous boundaries.

    A confirmed timeout successor may replace the handle on the same binding.
    Operation-specific receipts still fence each individual RPC.
    """

    def __init__(self, query):
        self.query = query
        self.run = run_context(query)
        self.binding = binding_for(query)
        self._run_id = self.binding.run_id
        self.handle = self.binding.handle
        self.context = execution_context_for(query)
        self.outputs = self.run.require_outputs(self._run_id)
        self._turn = self.run.turn

    @property
    def session_id(self):
        return self.handle.session_id

    def check_target(self) -> None:
        """Transfers must stay on the exact generation selected before reading input."""
        self.check()
        if self.binding.handle != self.handle:
            raise BoxSessionNotFoundError(
                t('Bound Box generation is no longer available; start a new run and explicitly acquire a Box')
            )

    def check(self):
        if (
            run_context(self.query) is not self.run
            or binding_for(self.query) is not self.binding
            or self.binding.run_id != self._run_id
            or self.binding.session_id != self.session_id
            or self.run.require_outputs(self._run_id) is not self.outputs
            or self.run.turn is not self._turn
            or (self._turn is not None and (self._turn.closed or self._turn.run_id != self._run_id))
            or execution_context_for(self.query) != self.context
        ):
            raise BoxValidationError('Box operation no longer belongs to the active run')

    def can_cleanup(self) -> bool:
        try:
            self.check()
        except BoxValidationError:
            return False
        return True
