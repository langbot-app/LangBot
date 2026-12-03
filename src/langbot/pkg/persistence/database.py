from __future__ import annotations

import abc
from typing import TYPE_CHECKING

import sqlalchemy
import sqlalchemy.ext.asyncio as sqlalchemy_asyncio

if TYPE_CHECKING:
    from ..core import app
    from .mgr import PersistenceManager


preregistered_managers: list[type[BaseDatabaseManager]] = []


def manager_class(name: str) -> None:
    """Register a database manager class"""

    def decorator(cls: type[BaseDatabaseManager]) -> type[BaseDatabaseManager]:
        cls.name = name
        preregistered_managers.append(cls)
        return cls

    return decorator


class BaseDatabaseManager(abc.ABC):
    """Base database manager class"""

    name: str

    ap: app.Application

    engine: sqlalchemy_asyncio.AsyncEngine

    def __init__(
        self,
        ap: app.Application,
        *,
        url_override: sqlalchemy.engine.URL | None = None,
    ) -> None:
        self.ap = ap
        self.url_override = url_override
        self.persistence_mode: str | None = None

    @abc.abstractmethod
    async def initialize(self) -> None:
        pass

    def get_engine(self) -> sqlalchemy_asyncio.AsyncEngine:
        return self.engine

    async def upgrade_schema(self, manager: PersistenceManager, *, release_bootstrap: bool) -> None:
        raise NotImplementedError

    async def prepare_migration(self, current_rev: str, target_revision: str) -> None:
        """Apply dialect-specific steps before the ordinary Alembic upgrade."""

    async def checkpoint_after_migration(self) -> None:
        pass

    def enable_foreign_keys(self) -> None:
        pass

    async def enable_foreign_keys_after_migration(self) -> None:
        pass

    async def reclaim_storage(self) -> None:
        pass
