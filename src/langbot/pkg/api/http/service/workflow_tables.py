"""Data tables of a Workspace: small tables workflows add rows to, look rows up in, update and delete.

A table has typed columns; a row is a JSON object of those columns. Filters, order and
limits run in Python over the rows of one table, which keeps the storage portable and
bounds what one table may hold (``MAX_ROWS``).
"""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Any

import sqlalchemy as sa

from ....entity.persistence.workflow import WorkflowTable, WorkflowTableRow
from ....persistence.workspace_metadata import upsert_workspace_metadata
from ....workflow.values import number, yes_no
from ....workspace.errors import WorkspaceNotFoundError
from .tenant import TenantContext, require_workspace_uuid

COLUMN_TYPES = ('text', 'number', 'boolean', 'date')
MAX_TABLES = 100
MAX_COLUMNS = 50
MAX_ROWS = 10_000
MAX_ROW_CHARS = 64_000
MAX_PAGE = 200
FILTER_OPS = ('equals', 'not_equals', 'contains', 'not_contains', 'gt', 'gte', 'lt', 'lte', 'is_empty', 'not_empty')
STEP_ACTIONS = ('insert', 'find', 'update', 'delete', 'count')


class TableError(ValueError):
    pass


def _now():
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def _columns(columns: Any) -> list[dict]:
    if not isinstance(columns, list) or not columns:
        raise TableError('A table needs at least one column')
    if len(columns) > MAX_COLUMNS:
        raise TableError(f'A table has at most {MAX_COLUMNS} columns')
    result, keys = [], set()
    for column in columns:
        if not isinstance(column, dict):
            raise TableError('Each column is an object with key, label and type')
        key = column.get('key')
        if not isinstance(key, str) or not key.isidentifier() or len(key) > 64 or key in ('id', 'created_at'):
            raise TableError(f'Invalid column key: {key!r}')
        if key in keys:
            raise TableError(f'Duplicate column: {key}')
        kind = column.get('type', 'text')
        if kind not in COLUMN_TYPES:
            raise TableError(f'Unknown column type: {kind}')
        keys.add(key)
        label = str(column.get('label') or key)[:100]
        result.append({'key': key, 'label': label, 'type': kind})
    return result


def _cell(kind: str, value: Any) -> Any:
    if value is None or value == '':
        return None
    if kind == 'number':
        parsed = number(value)
        if parsed is None:
            raise TableError(f'Not a number: {value!r}')
        return parsed
    if kind == 'boolean':
        parsed = yes_no(value)
        if parsed is None:
            raise TableError(f'Not yes or no: {value!r}')
        return parsed
    if kind == 'date':
        if isinstance(value, (datetime.date, datetime.datetime)):
            return value.isoformat()
        try:
            return datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00')).isoformat()
        except ValueError:
            try:
                return datetime.date.fromisoformat(str(value)).isoformat()
            except ValueError as exc:
                raise TableError(f'Not a date: {value!r}') from exc
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _values(columns: list[dict], values: Any, *, partial: bool) -> dict:
    if not isinstance(values, dict):
        raise TableError('Row values are an object of column keys')
    types = {column['key']: column['type'] for column in columns}
    unknown = sorted(set(values) - set(types))
    if unknown:
        raise TableError(f'Unknown column: {", ".join(unknown)}')
    row = {key: _cell(types[key], value) for key, value in values.items()}
    if not partial:
        row = {key: row.get(key) for key in types}
    if len(json.dumps(row, ensure_ascii=False)) > MAX_ROW_CHARS:
        raise TableError(f'A row holds at most {MAX_ROW_CHARS} characters')
    return row


def _comparable(kind: str, value: Any):
    if kind == 'number':
        return number(value)
    if kind == 'boolean':
        return yes_no(value)
    return None if value is None else str(value)


def _matches(row: dict, filters: list[dict], types: dict) -> bool:
    for rule in filters:
        column, op, other = rule.get('column'), rule.get('op', 'equals'), rule.get('value')
        if column == 'id':
            left, kind = row['id'], 'text'
        elif column in types:
            left, kind = row['values'].get(column), types[column]
        else:
            raise TableError(f'Unknown column: {column}')
        if op not in FILTER_OPS:
            raise TableError(f'Unknown filter: {op}')
        empty = left is None or left == ''
        if op in ('is_empty', 'not_empty'):
            if empty != (op == 'is_empty'):
                return False
            continue
        a, b = _comparable(kind, left), _comparable(kind, other)
        if op in ('contains', 'not_contains'):
            found = str(b or '').casefold() in str(a or '').casefold()
            if found != (op == 'contains'):
                return False
            continue
        if op in ('equals', 'not_equals'):
            if (a == b) != (op == 'equals'):
                return False
            continue
        if a is None or b is None:
            return False
        try:
            ok = {'gt': a > b, 'gte': a >= b, 'lt': a < b, 'lte': a <= b}[op]
        except TypeError:
            return False
        if not ok:
            return False
    return True


class _Table:
    """A detached table record."""

    def __init__(self, row):
        self.uuid, self.name, self.description = row.uuid, row.name, row.description
        self.columns, self.updated_at = list(row.columns or []), row.updated_at


class WorkflowTableService:
    def __init__(self, ap):
        self.ap = ap

    async def _read(self, workspace: str, statement, *, scalars=False) -> list:
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            result = await uow.execute(statement)
            return [_Table(row) for row in result.scalars().all()] if scalars else list(result.all())

    # Tables

    def _public(self, row, count: int | None = None) -> dict:
        data = {
            'uuid': row.uuid,
            'name': row.name,
            'description': row.description or '',
            'columns': row.columns,
            'updated_at': row.updated_at.isoformat() + 'Z' if row.updated_at else None,
        }
        if count is not None:
            data['row_count'] = count
        return data

    async def _table(self, workspace: str, table_uuid: str):
        found = await self._read(
            workspace,
            sa.select(WorkflowTable).where(WorkflowTable.workspace_uuid == workspace, WorkflowTable.uuid == table_uuid),
            scalars=True,
        )
        if not found:
            raise WorkspaceNotFoundError('Table not found')
        return found[0]

    async def _count(self, workspace: str, table_uuid: str) -> int:
        rows = await self._read(
            workspace,
            sa.select(sa.func.count())
            .select_from(WorkflowTableRow)
            .where(WorkflowTableRow.workspace_uuid == workspace, WorkflowTableRow.table_uuid == table_uuid),
        )
        return int(rows[0][0] or 0)

    async def list_tables(self, context: TenantContext) -> list[dict]:
        workspace = require_workspace_uuid(context)
        tables = await self._read(
            workspace,
            sa.select(WorkflowTable).where(WorkflowTable.workspace_uuid == workspace).order_by(WorkflowTable.name),
            scalars=True,
        )
        counts = {}
        if tables:
            rows = await self._read(
                workspace,
                sa.select(WorkflowTableRow.table_uuid, sa.func.count())
                .where(WorkflowTableRow.workspace_uuid == workspace)
                .group_by(WorkflowTableRow.table_uuid),
            )
            counts = {table_uuid: count for table_uuid, count in rows}
        return [self._public(table, counts.get(table.uuid, 0)) for table in tables]

    async def get_table(self, context: TenantContext, table_uuid: str) -> dict:
        workspace = require_workspace_uuid(context)
        table = await self._table(workspace, table_uuid)
        return self._public(table, await self._count(workspace, table_uuid))

    async def create_table(self, context: TenantContext, name: str, columns: list, description: str = '') -> dict:
        workspace = require_workspace_uuid(context)
        name = (name or '').strip()
        if not name:
            raise TableError('A table needs a name')
        table_uuid = str(uuid.uuid4())
        now = _now()
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.table') as uow:
            if self.ap.persistence_mgr.get_db_engine().dialect.name == 'postgresql':
                await upsert_workspace_metadata(
                    uow, workspace, 'workflow_table_quota', '', target=self.ap.persistence_mgr
                )
            await uow.execute(
                sa.insert(WorkflowTable).values(
                    uuid=table_uuid,
                    workspace_uuid=workspace,
                    name=name[:255],
                    description=description or '',
                    columns=_columns(columns),
                    created_at=now,
                    updated_at=now,
                )
            )
            count = await uow.execute(
                sa.select(sa.func.count()).select_from(WorkflowTable).where(WorkflowTable.workspace_uuid == workspace)
            )
            if count.scalar_one() > MAX_TABLES:
                raise TableError(f'A workspace has at most {MAX_TABLES} tables')
        return await self.get_table(context, table_uuid)

    async def update_table(
        self, context: TenantContext, table_uuid: str, *, name=None, description=None, columns=None
    ) -> dict:
        """Rename, describe or change columns; values of a removed column stay hidden in its rows."""
        workspace = require_workspace_uuid(context)
        await self._table(workspace, table_uuid)
        values: dict[str, Any] = {'updated_at': _now()}
        if name is not None:
            if not name.strip():
                raise TableError('A table needs a name')
            values['name'] = name.strip()[:255]
        if description is not None:
            values['description'] = description
        if columns is not None:
            values['columns'] = _columns(columns)
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.table') as uow:
            await uow.execute(
                sa.update(WorkflowTable)
                .where(WorkflowTable.workspace_uuid == workspace, WorkflowTable.uuid == table_uuid)
                .values(**values)
            )
        return await self.get_table(context, table_uuid)

    async def delete_table(self, context: TenantContext, table_uuid: str) -> None:
        workspace = require_workspace_uuid(context)
        await self._table(workspace, table_uuid)
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.table') as uow:
            await uow.execute(
                sa.delete(WorkflowTableRow).where(
                    WorkflowTableRow.workspace_uuid == workspace, WorkflowTableRow.table_uuid == table_uuid
                )
            )
            await uow.execute(
                sa.delete(WorkflowTable).where(
                    WorkflowTable.workspace_uuid == workspace, WorkflowTable.uuid == table_uuid
                )
            )

    # Rows

    async def _lock_table(self, uow, workspace, table_uuid):
        result = await uow.execute(
            sa.update(WorkflowTable)
            .where(WorkflowTable.workspace_uuid == workspace, WorkflowTable.uuid == table_uuid)
            .values(updated_at=WorkflowTable.updated_at)
            .returning(WorkflowTable)
        )
        table = result.scalar_one_or_none()
        if table is None:
            raise WorkspaceNotFoundError('Table not found')
        return table

    async def _rows(self, workspace: str, table) -> list[dict]:
        result = await self._read(
            workspace,
            sa.select(WorkflowTableRow.uuid, WorkflowTableRow.data, WorkflowTableRow.created_at)
            .where(WorkflowTableRow.workspace_uuid == workspace, WorkflowTableRow.table_uuid == table.uuid)
            .order_by(WorkflowTableRow.created_at, WorkflowTableRow.uuid)
            .limit(MAX_ROWS + 1),
        )
        keys = [column['key'] for column in table.columns]
        rows = []
        for row_uuid, data, created_at in result:
            stored = json.loads(data) if data else {}
            rows.append(
                {
                    'id': row_uuid,
                    'values': {key: stored.get(key) for key in keys},
                    'created_at': created_at.isoformat() + 'Z' if created_at else None,
                }
            )
        return rows

    def _select(self, table, rows: list[dict], filters, order_by, descending: bool) -> list[dict]:
        types = {column['key']: column['type'] for column in table.columns}
        filters = [] if filters is None else filters
        if not isinstance(filters, list) or not all(isinstance(rule, dict) for rule in filters):
            raise TableError('Filters must be a list of conditions')
        found = [row for row in rows if _matches(row, filters, types)]
        if order_by:
            if order_by not in types and order_by != 'created_at':
                raise TableError(f'Unknown column: {order_by}')
            kind = types.get(order_by, 'text')

            def key(row):
                value = row['created_at'] if order_by == 'created_at' else row['values'].get(order_by)
                value = _comparable(kind, value)
                return (value is None, value if value is not None else 0)

            found.sort(key=key, reverse=descending)
        elif descending:
            found.reverse()
        return found

    async def list_rows(
        self,
        context: TenantContext,
        table_uuid: str,
        *,
        filters=None,
        order_by=None,
        descending=False,
        offset=0,
        limit=50,
    ) -> dict:
        workspace = require_workspace_uuid(context)
        table = await self._table(workspace, table_uuid)
        found = self._select(table, await self._rows(workspace, table), filters, order_by, descending)
        limit = max(1, min(int(limit), MAX_PAGE))
        offset = max(0, int(offset))
        return {'rows': found[offset : offset + limit], 'total': len(found)}

    async def add_row(self, context: TenantContext, table_uuid: str, values: dict) -> dict:
        workspace = require_workspace_uuid(context)
        row_uuid = str(uuid.uuid4())
        now = _now()
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.table') as uow:
            table = await self._lock_table(uow, workspace, table_uuid)
            row = _values(table.columns, values, partial=False)
            if await self._count(workspace, table_uuid) >= MAX_ROWS:
                raise TableError(f'A table holds at most {MAX_ROWS} rows')
            await uow.execute(
                sa.insert(WorkflowTableRow).values(
                    uuid=row_uuid,
                    workspace_uuid=workspace,
                    table_uuid=table_uuid,
                    data=json.dumps(row, ensure_ascii=False),
                    created_at=now,
                    updated_at=now,
                )
            )
        return {'id': row_uuid, 'values': row, 'created_at': now.isoformat() + 'Z'}

    async def update_rows(
        self, context: TenantContext, table_uuid: str, values: dict, *, filters=None, row_id=None, limit=None
    ) -> list[dict]:
        """Change the given columns of the matching rows (one row by id, or rows matching filters)."""
        workspace = require_workspace_uuid(context)
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.table') as uow:
            table = await self._lock_table(uow, workspace, table_uuid)
            change = _values(table.columns, values, partial=True)
            targets = self._targets(table, await self._rows(workspace, table), filters, row_id, limit)
            for row in targets:
                row['values'] = _values(table.columns, {**row['values'], **change}, partial=False)
                await uow.execute(
                    sa.update(WorkflowTableRow)
                    .where(WorkflowTableRow.workspace_uuid == workspace, WorkflowTableRow.uuid == row['id'])
                    .values(data=json.dumps(row['values'], ensure_ascii=False), updated_at=_now())
                )
        return targets

    async def delete_rows(
        self, context: TenantContext, table_uuid: str, *, filters=None, row_id=None, limit=None
    ) -> int:
        workspace = require_workspace_uuid(context)
        async with self.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.table') as uow:
            table = await self._lock_table(uow, workspace, table_uuid)
            targets = self._targets(table, await self._rows(workspace, table), filters, row_id, limit)
            if targets:
                await uow.execute(
                    sa.delete(WorkflowTableRow).where(
                        WorkflowTableRow.workspace_uuid == workspace,
                        WorkflowTableRow.uuid.in_([row['id'] for row in targets]),
                    )
                )
        return len(targets)

    def _targets(self, table, rows, filters, row_id, limit) -> list[dict]:
        if row_id:
            found = [row for row in rows if row['id'] == row_id]
            if not found:
                raise WorkspaceNotFoundError('Row not found')
            return found
        if not filters:
            raise TableError('Say which rows: a row id or at least one filter')
        found = self._select(table, rows, filters, None, False)
        return found[: max(1, min(int(limit), MAX_PAGE))] if limit else found

    # The workflow step

    async def step(self, context: TenantContext, config: dict, *, simulate: bool = False) -> dict:
        """What the table step does; its outputs: rows, row, count, id.

        A simulated (test) run reads for real but checks writes without making them.
        """
        table_uuid = config.get('table')
        action = config.get('action')
        if action not in STEP_ACTIONS:
            raise TableError(f'Unknown table action: {action}')
        if simulate and action in ('insert', 'update', 'delete'):
            table = await self._table(require_workspace_uuid(context), table_uuid)
            if action == 'insert':
                row = _values(table.columns, config.get('values') or {}, partial=False)
                return {'rows': [row], 'row': row, 'count': 1, 'id': None}
            if action == 'update':
                _values(table.columns, config.get('values') or {}, partial=True)
            return {'rows': [], 'row': None, 'count': 0, 'id': None}
        filters = config.get('filters') or []
        limit = config.get('limit')
        if action == 'insert':
            row = await self.add_row(context, table_uuid, config.get('values') or {})
            return {'rows': [row['values']], 'row': row['values'], 'count': 1, 'id': row['id']}
        if action in ('find', 'count'):
            page = await self.list_rows(
                context,
                table_uuid,
                filters=filters,
                order_by=config.get('order_by') or None,
                descending=config.get('descending') is True,
                limit=int(limit) if limit else (MAX_PAGE if action == 'find' else 1),
            )
            values = [{'id': row['id'], **row['values']} for row in page['rows']]
            if action == 'count':
                return {'rows': [], 'row': None, 'count': page['total'], 'id': None}
            return {
                'rows': values,
                'row': values[0] if values else None,
                'count': len(values),
                'id': values[0]['id'] if values else None,
            }
        if action == 'update':
            changed = await self.update_rows(
                context,
                table_uuid,
                config.get('values') or {},
                filters=filters,
                row_id=config.get('row_id'),
                limit=limit,
            )
            values = [{'id': row['id'], **row['values']} for row in changed]
            return {
                'rows': values,
                'row': values[0] if values else None,
                'count': len(values),
                'id': values[0]['id'] if values else None,
            }
        removed = await self.delete_rows(context, table_uuid, filters=filters, row_id=config.get('row_id'), limit=limit)
        return {'rows': [], 'row': None, 'count': removed, 'id': None}


def shared_tables(ap) -> WorkflowTableService:
    service = getattr(ap, '_workflow_table_service', None)
    if service is None:
        service = ap._workflow_table_service = WorkflowTableService(ap)
    return service
