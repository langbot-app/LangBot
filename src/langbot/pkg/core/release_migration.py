from __future__ import annotations

import asyncio

from ..persistence.release_migration import run_cloud_release_migration
from . import app as core_app
from .stages.load_config import LoadConfigStage
from .stages.setup_logger import SetupLoggerStage


async def run_cloud_release_migration_from_config(loop: asyncio.AbstractEventLoop) -> None:
    """Load only process configuration/logging, then run the one-shot job."""

    ap = core_app.Application()
    ap.event_loop = loop
    await LoadConfigStage().run(ap)
    await SetupLoggerStage().run(ap)
    await run_cloud_release_migration(ap)
