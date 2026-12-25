"""Deleting a memory key that is not there leaves memory as it was."""

import contextlib
import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.workflow import WorkflowMemory
from langbot.pkg.workflow.memory import RunMemory, apply_items


def test_deleting_a_missing_nested_key_creates_no_parents():
    values = {}
    assert apply_items(values, [{'key': 'a.b.c', 'op': 'delete'}]) == {'a.b.c': None}
    assert values == {}


def test_deleting_under_an_existing_parent_still_works():
    values = {'a': {'b': {'c': 1, 'd': 2}}, 'x': 1}
    apply_items(values, [{'key': 'a.b.c', 'op': 'delete'}, {'key': 'a.z.y', 'op': 'delete'}])
    assert values == {'a': {'b': {'d': 2}}, 'x': 1}


def test_deleting_below_a_value_that_is_not_a_map_is_refused():
    with pytest.raises(ValueError, match='not a map'):
        apply_items({'a': 1}, [{'key': 'a.b', 'op': 'delete'}])


def test_deleting_below_a_stored_none_is_refused():
    values = {'a': None}
    with pytest.raises(ValueError, match='not a map'):
        apply_items(values, [{'key': 'a.b', 'op': 'delete'}])
    assert values == {'a': None}


def test_setting_a_nested_key_still_creates_its_parents():
    values = {}
    apply_items(values, [{'key': 'a.b.c', 'value': 1}])
    assert values == {'a': {'b': {'c': 1}}}


async def test_a_stored_memory_is_unchanged_by_deleting_a_missing_key(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "m.db"}')
    async with engine.begin() as conn:
        await conn.execute(
            sa.text(
                'CREATE TABLE workflow_memory (id INTEGER PRIMARY KEY, workspace_uuid VARCHAR(36) NOT NULL, '
                'workflow_uuid VARCHAR(255) NOT NULL, scope VARCHAR(16) NOT NULL, scope_id VARCHAR(255) NOT NULL, '
                'key VARCHAR(255) NOT NULL, value TEXT NOT NULL, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, '
                'expires_at DATETIME, UNIQUE (workspace_uuid, workflow_uuid, scope, scope_id, key))'
            )
        )

        @contextlib.asynccontextmanager
        async def uow(workspace, operation=None):
            yield conn

        manager = SimpleNamespace(execute_async=conn.execute, tenant_write_uow=uow, db=SimpleNamespace(name='sqlite'))
        memory = RunMemory(manager, 'w', 'wf', 'p', 'u', None)

        async def stored():
            rows = await conn.execute(sa.select(WorkflowMemory.key, WorkflowMemory.value))
            return {row.key: json.loads(row.value) for row in rows}

        await memory.write('user', [{'key': 'a.b.c', 'op': 'delete'}])
        assert await stored() == {}
        assert memory.values['user'] == {}

        await memory.write('user', [{'key': 'a.k', 'value': 1}])
        await memory.write('user', [{'key': 'a.b.c', 'op': 'delete'}])
        assert await stored() == {'a': {'k': 1}}
    await engine.dispose()
