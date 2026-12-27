"""Host-only identity of the temporary sandbox shared by steps of one execution."""

from __future__ import annotations

import hashlib
import re
from typing import Literal
from dataclasses import dataclass, field

from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError

from .box_session_id import matches_logical_id


@dataclass(slots=True)
class SharedSandbox:
    """Keep the first actual Box incarnation across steps, never across independent executions."""

    workspace_uuid: str
    scope: str
    owner: Literal['external', 'workflow', 'run'] = field(default='external', kw_only=True)
    receipt: tuple[str, str] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.workspace_uuid or not re.fullmatch(r'(?:workflow|scheduled)-[a-f0-9]{64}', self.scope):
            raise BoxValidationError('Invalid shared sandbox scope')

    @classmethod
    def for_workflow(cls, workspace_uuid: str, run_id: str) -> SharedSandbox:
        if not run_id:
            raise BoxValidationError('A shared workflow sandbox requires a run ID')
        digest = hashlib.sha256(f'{workspace_uuid}\0{run_id}'.encode()).hexdigest()
        return cls(workspace_uuid, f'workflow-{digest}', owner='workflow')

    @classmethod
    def for_run(cls, workspace_uuid: str, run_id: str) -> SharedSandbox:
        """The host ledger gives each attempt its own identity, including retries."""
        if not run_id:
            raise BoxValidationError('A private sandbox requires a run ID')
        key = f'input\0{workspace_uuid}\0{run_id}'
        return cls(workspace_uuid, 'scheduled-' + hashlib.sha256(key.encode()).hexdigest(), owner='run')

    def require_workspace(self, workspace_uuid: str) -> None:
        if self.workspace_uuid != workspace_uuid:
            raise BoxValidationError('Shared sandbox belongs to another Workspace')

    def pin(self, session: dict) -> tuple[str, str]:
        # Box applies backend and workspace-limit suffixes to logical IDs.
        actual = session.get('session_id')
        if not isinstance(actual, str) or not matches_logical_id(actual, self.scope):
            raise BoxValidationError('Shared sandbox scope was not preserved')
        generation = session.get('session_generation')
        if not isinstance(generation, str) or not generation:
            raise BoxValidationError('A shared sandbox requires Box Runtime session generations')
        if self.receipt is not None and self.receipt != (actual, generation):
            raise BoxSessionNotFoundError('The shared sandbox expired or was replaced. Restart the task.')
        self.receipt = (actual, generation)
        return self.receipt
