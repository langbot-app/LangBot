"""Core identities for a Box invocation. No Runner-supplied ownership or provider secrets."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from langbot_plugin.box.errors import BoxValidationError

from ..api.context import ExecutionContext
from ..api.http.service.tenant import require_workspace_uuid

if TYPE_CHECKING:
    from ..agent.runner.output_files import RunOutputs
    from .runner import RunBoxBinding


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
        agent = getattr(query, '_agent_box_turn', None)
        if shared is not None:
            kind = 'workflow' if shared.scope.startswith('workflow-') else 'scheduled'
            owner = shared.scope
        elif agent is not None:
            kind, owner = 'agent', agent.name
        elif isinstance(query, BoxRunContext):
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
        # Runner IDs are stable digests, host-assigned scopes or 'global'.
        # Core appends deployment revisions after selecting the scope.
        return self.session_id == logical_id or self.session_id.startswith(
            (logical_id + '-limits-', logical_id + '-backend-')
        )

    @classmethod
    def from_session(cls, scope: BoxScope, item: dict) -> SessionHandle:
        generation = item.get('session_generation')
        if not isinstance(generation, str) or not generation.strip():
            raise BoxValidationError(
                'Box Runtime does not expose session generations; upgrade Core and Box Runtime together'
            )
        return cls(scope, item['session_id'], generation, item.get('backend_name'), item.get('sandbox_config_revision'))


class BoxRunGuard:
    """Capture the run once and recheck it at asynchronous Box boundaries.

    A confirmed timeout successor may update the generation on the same
    binding. Operation-specific receipts still fence each individual RPC.
    """

    def __init__(self, box, query):
        from ..agent.runner.output_files import outputs_for
        from .runner import binding_for

        self._box = box
        self._query = query
        self.binding = binding_for(query)
        self._run_id = self.binding.run_id
        self.session_id = self.binding.session_id
        self.context = box._query_execution_context(query)
        self._outputs = outputs_for(query, run_id=self._run_id)
        self._turn = self._current_turn()
        self._receipts = getattr(query, '_box_acquisitions', None)

    def _current_turn(self):
        return getattr(self._query, '_agent_box_turn', None) or getattr(self._query, '_managed_box_turn', None)

    def check(self):
        from ..agent.runner.output_files import outputs_for
        from .runner import binding_for

        if (
            binding_for(self._query) is not self.binding
            or self.binding.run_id != self._run_id
            or self.binding.session_id != self.session_id
            or outputs_for(self._query, run_id=self._run_id) is not self._outputs
            or getattr(self._query, '_box_acquisitions', None) is not self._receipts
            or self._current_turn() is not self._turn
            or (self._turn is not None and (self._turn.closed or self._turn.run_id != self._run_id))
            or self._box._query_execution_context(self._query) != self.context
        ):
            raise BoxValidationError('Box operation no longer belongs to the active run')

    def can_cleanup(self) -> bool:
        # A late callback must not run cleanup scripts on a reused Query.
        try:
            self.check()
        except BoxValidationError:
            return False
        return True


@dataclass(slots=True)
class BoxRunContext:
    """Context for Core assistant tools, without a pipeline Query or any Runner authority.

    The shared native-tool and file adapters read the same binding, execution
    context and pinned Workspace settings as on a Runner invocation.
    """

    run_id: str
    _execution_context: ExecutionContext
    _sandbox_backend: str | None
    _sandbox_e2b_config: dict = field(repr=False)
    _sandbox_limits: dict
    _managed_assistant: bool
    _box_binding: RunBoxBinding | None = field(default=None, init=False, repr=False)
    _run_outputs: RunOutputs | None = field(default=None, init=False, repr=False)
    variables: dict = field(default_factory=dict, init=False, repr=False)

    @property
    def query_id(self) -> str:
        return self.run_id

    @property
    def query_uuid(self) -> str:
        return self.run_id
