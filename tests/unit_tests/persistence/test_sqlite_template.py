"""Tests verifying per-test isolation and pragma fidelity for sqlite_template."""

from __future__ import annotations

import sqlalchemy
import pytest

from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace
from tests.utils.sqlite_template import (
    _get_template_path,
    create_template_async_engine,
    materialize_sqlite_db,
)


@pytest.mark.asyncio
async def test_materialized_databases_are_completely_isolated(tmp_path):
    engine_a = create_template_async_engine(tmp_path / 'a.db')
    engine_b = create_template_async_engine(tmp_path / 'b.db')
    try:
        async with engine_a.begin() as conn:
            await conn.execute(
                sqlalchemy.insert(Workspace).values(
                    uuid='ws-isolation-a',
                    instance_uuid='inst-a',
                    name='A',
                    slug='a',
                    source='cloud_projection',
                )
            )
        async with engine_b.connect() as conn:
            rows = (await conn.execute(sqlalchemy.select(Workspace.uuid))).scalars().all()
            assert rows == []
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


@pytest.mark.asyncio
async def test_init_pragmas_produce_distinct_cached_templates_and_persist_auto_vacuum(tmp_path):
    plain = _get_template_path()
    incremental = _get_template_path(init_pragmas=('PRAGMA auto_vacuum=INCREMENTAL',))
    assert plain != incremental
    assert _get_template_path(init_pragmas=('PRAGMA auto_vacuum=INCREMENTAL',)) == incremental

    engine = create_template_async_engine(
        tmp_path / 'incremental.db',
        init_pragmas=('PRAGMA auto_vacuum=INCREMENTAL',),
    )
    try:
        async with engine.connect() as conn:
            mode = (await conn.exec_driver_sql('PRAGMA auto_vacuum')).scalar_one()
            # SQLite PRAGMA auto_vacuum: 0=NONE, 1=FULL, 2=INCREMENTAL
            assert mode == 2
    finally:
        await engine.dispose()


def test_subset_tables_builds_distinct_template(tmp_path):
    full_tpl = _get_template_path()
    subset_tpl = _get_template_path(tables=[User.__table__, Workspace.__table__])
    assert full_tpl != subset_tpl
    dest = materialize_sqlite_db(tmp_path / 'subset.db', tables=[User.__table__, Workspace.__table__])
    sync_engine = sqlalchemy.create_engine(f'sqlite:///{dest}')
    try:
        tables = sqlalchemy.inspect(sync_engine).get_table_names()
        assert sorted(tables) == sorted([User.__tablename__, Workspace.__tablename__])
    finally:
        sync_engine.dispose()
