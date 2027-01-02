"""Process-cached SQLite schema template for fast, isolated per-test databases.

Calling ``Base.metadata.create_all`` on every test function runs 100+ DDL
statements per test. Instead, build one template SQLite file per unique
``(metadata, tables, init_pragmas)`` signature inside a process-scoped
temporary directory and copy it to each test's ``tmp_path`` via
``shutil.copyfile``. Every test still receives a completely independent
SQLite database file on disk.
"""

from __future__ import annotations

import atexit
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterable

import sqlalchemy
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from langbot.pkg.entity.persistence.base import Base

_LOCK = threading.Lock()
_TEMP_DIR: Path | None = None
_TEMPLATES: dict[tuple[int, tuple[str, ...], tuple[str, ...]], Path] = {}
_COUNTER = 0


def _ensure_temp_dir() -> Path:
    global _TEMP_DIR
    if _TEMP_DIR is None:
        raw = tempfile.mkdtemp(prefix='langbot-sqlite-template-')
        _TEMP_DIR = Path(raw)
        atexit.register(shutil.rmtree, raw, True)
    return _TEMP_DIR


def _get_template_path(
    *,
    metadata: sqlalchemy.MetaData = Base.metadata,
    tables: Iterable[sqlalchemy.Table] | None = None,
    init_pragmas: Iterable[str] = (),
) -> Path:
    if tables is None and 'workspaces' in metadata.tables and 'users' not in metadata.tables:
        import langbot.pkg.entity.persistence.user  # noqa: F401 -- FK target for workspaces
    table_list = list(tables) if tables is not None else None
    table_names = (
        tuple(sorted(t.name for t in table_list)) if table_list is not None else tuple(sorted(metadata.tables.keys()))
    )
    pragmas = tuple(init_pragmas)
    cache_key = (id(metadata), table_names, pragmas)

    with _LOCK:
        cached = _TEMPLATES.get(cache_key)
        if cached is not None and cached.is_file():
            return cached

        global _COUNTER
        _COUNTER += 1
        template_dir = _ensure_temp_dir()
        template_path = template_dir / f'template-{_COUNTER}.sqlite'

        sync_engine = sqlalchemy.create_engine(f'sqlite:///{template_path}')
        try:
            with sync_engine.begin() as conn:
                for pragma in pragmas:
                    conn.exec_driver_sql(pragma)
                if table_list is not None:
                    metadata.create_all(conn, tables=table_list)
                else:
                    metadata.create_all(conn)
        finally:
            sync_engine.dispose()

        _TEMPLATES[cache_key] = template_path
        return template_path


def materialize_sqlite_db(
    dest: Path | str,
    *,
    metadata: sqlalchemy.MetaData = Base.metadata,
    tables: Iterable[sqlalchemy.Table] | None = None,
    init_pragmas: Iterable[str] = (),
) -> Path:
    """Copy a process-cached schema template SQLite database to *dest*."""
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    template_path = _get_template_path(metadata=metadata, tables=tables, init_pragmas=init_pragmas)
    shutil.copyfile(template_path, dest_path)
    return dest_path


def create_template_async_engine(
    dest: Path | str,
    *,
    metadata: sqlalchemy.MetaData = Base.metadata,
    tables: Iterable[sqlalchemy.Table] | None = None,
    init_pragmas: Iterable[str] = (),
    **engine_kwargs: Any,
) -> AsyncEngine:
    """Materialize a fresh template SQLite DB at *dest* and open an AsyncEngine."""
    db_path = materialize_sqlite_db(dest, metadata=metadata, tables=tables, init_pragmas=init_pragmas)
    engine = create_async_engine(URL.create('sqlite+aiosqlite', database=str(db_path)), **engine_kwargs)
    if 'resource_urls' in metadata.tables:
        from langbot.pkg.persistence import resource_urls

        resource_urls.install(engine.sync_engine)
    return engine
