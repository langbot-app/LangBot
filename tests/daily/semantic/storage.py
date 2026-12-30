"""Fresh SQLite state per generated example, including Hypothesis shrink attempts."""

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence.mgr import PersistenceManager


@asynccontextmanager
async def storage(*models, path: Path | None = None):
    fresh = path is None or not path.exists()
    engine = create_async_engine(URL.create('sqlite+aiosqlite', database=str(path) if path else ':memory:'))
    manager = PersistenceManager(SimpleNamespace())
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    try:
        if fresh:
            async with engine.begin() as conn:
                await conn.run_sync(lambda db: Base.metadata.create_all(db, tables=[t.__table__ for t in models]))
        yield manager
    finally:
        await engine.dispose()
