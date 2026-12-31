"""Evidence retained while a failed backend start still owns capacity."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .backend import BaseSandboxBackend
    from .workspace_storage import DurableWorkspace


class StartProbeResult(str, Enum):
    NEVER_STARTED = "never_started"
    STOPPED = "stopped"
    LIVE = "live"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class FailedStartAttempt:
    session_id: str
    backend: BaseSandboxBackend
    workspace_key: tuple[str, str] | None
    owned_workspace: tuple[str, int, int]
    backend_session_id: str | None = None
    container_name: str | None = None
    session_dir: str | None = None
    volume: DurableWorkspace | None = None
    workspace_start_pending: bool = True
    start_resolved: bool = False
    attempt_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    failed_at: float = field(default_factory=time.monotonic)
    next_probe_at: float = field(default_factory=time.monotonic)
    probe_attempts: int = 0
    last_probe_result: StartProbeResult | None = None
    last_error: str | None = None
    probing: bool = False
    placement_generation: int | None = None
