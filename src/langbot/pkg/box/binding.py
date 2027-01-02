"""Core identities for a Box invocation. No Runner-supplied ownership or provider secrets."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError

from ..api.context import ExecutionContext
from ..entity.box_session_id import matches_logical_id
from ..entity.shared_sandbox import SharedSandbox
from ..i18n import t
from ..api.http.service.tenant import require_workspace_uuid


if TYPE_CHECKING:
    from langbot_plugin.api.entities.builtin.runner.box import RunBoxFiles
    from .agent_workspace import AgentWorkspaceTurn
    from .managed_turn import ManagedBoxTurn


@dataclass(slots=True, eq=False)
class BoxContext:
    """Optional workspace state for one invocation. Input and output ownership stays with the run."""

    backend: str | None = None
    e2b_config: dict | None = field(default=None, repr=False)
    limits: dict | None = field(default=None, repr=False)
    shared: SharedSandbox | str | None = None
    assistant: bool = False
    managed_assistant: bool = False
    agent_turn: AgentWorkspaceTurn | None = field(default=None, repr=False)
    managed_turn: ManagedBoxTurn | None = field(default=None, repr=False)
    receipts: dict[str, SessionHandle] = field(default_factory=dict, repr=False)
    binding: RunBoxBinding | None = field(default=None, repr=False)
    file_plan: RunBoxFiles | None = field(default=None, repr=False)
    binding_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    setup_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def turn(self):
        return self.agent_turn or self.managed_turn

    def isolate(self, context: ExecutionContext, run_id: str):
        if self.shared is not None:
            raise BoxValidationError('A private run cannot share a workspace')
        self.shared = SharedSandbox.for_run(context.workspace_uuid, run_id)

    async def finish(self, service, context: ExecutionContext):
        if isinstance(self.shared, SharedSandbox) and self.shared.owner == 'run' and self.shared.receipt:
            await service.release_ephemeral_sandbox(context, self.shared)

    def release(self):
        self.receipts.clear()
        self.binding = None
        self.file_plan = None
        self.managed_turn = self.agent_turn = None
        self.e2b_config = self.limits = self.shared = None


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
        from ..agent.runner.run_context import run_context

        state = run_context(query).ensure_box()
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


def require_open_run(run, run_id=None):
    """Expose invocation failures as validation failures to sandbox callers."""
    from ..agent.runner.errors import RunValidationError

    try:
        run.require_open(run_id)
    except RunValidationError as exc:
        raise BoxValidationError(str(exc)) from exc


def binding_for(query, *, allow_closed=False) -> RunBoxBinding:
    from ..agent.runner.run_context import run_context

    state = run_context(query)
    binding = state.box.binding if state.box is not None else None
    if not allow_closed:
        require_open_run(state, getattr(binding, 'run_id', None))
    if not isinstance(binding, RunBoxBinding):
        raise BoxValidationError('Runner must bind a Box before using sandbox tools or files')
    return binding


def execution_context_for(query) -> ExecutionContext:
    from ..agent.runner.run_context import run_context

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
        from ..agent.runner.run_context import run_context

        self.query = query
        self.run = run_context(query)
        self.binding = binding_for(query)
        self._run_id = self.binding.run_id
        self.handle = self.binding.handle
        self.context = execution_context_for(query)
        self.outputs = self.run.require_outputs(self._run_id)
        self.box = self.run.box
        self._turn = self.box.turn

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
        from ..agent.runner.errors import RunValidationError

        try:
            self._check_binding()
        except RunValidationError as exc:
            raise BoxValidationError(str(exc)) from exc

    def _check_binding(self):
        from ..agent.runner.run_context import run_context

        if (
            run_context(self.query) is not self.run
            or binding_for(self.query) is not self.binding
            or self.binding.run_id != self._run_id
            or self.binding.session_id != self.session_id
            or self.run.require_outputs(self._run_id) is not self.outputs
            or self.run.box is not self.box
            or self.box.turn is not self._turn
            or (self._turn is not None and (self._turn.closed or self._turn.run_id != self._run_id))
            or execution_context_for(self.query) != self.context
        ):
            raise BoxValidationError('Box operation no longer belongs to the active run')

    def is_current(self) -> bool:
        try:
            self.check()
        except BoxValidationError:
            return False
        return True
