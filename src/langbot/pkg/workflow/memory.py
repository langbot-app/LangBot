"""Read and update workflow memory under the executing Workspace."""

import json
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from ..entity.persistence.workflow import WorkflowMemory
from ..persistence.dialect import upsert_insert
from ..storage.media import MediaCache


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def expiry(value, now=None):
    """When a value stops counting: ``day`` ends with the workflow's day, a number is hours."""
    if value in (None, '', 'never'):
        return None
    now = now or datetime.now(timezone.utc)
    if value == 'day':
        end = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        try:
            # Hours measure elapsed time, even when the workflow clock changes.
            start = now.astimezone(timezone.utc) if now.tzinfo is not None else now
            end = start + timedelta(hours=float(value))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError('The expiry must be a number of hours') from exc
    return end.astimezone(timezone.utc).replace(tzinfo=None)


def apply_items(values, items):
    changed = {}
    for item in items:
        key = item['key']
        path = key.split('.')
        if not all(path):
            raise ValueError('Memory keys must be non-empty')
        op = item.get('op', 'set')
        parent = values
        for segment in path[:-1]:
            # Deleting a key that is not there must not create its parents.
            parent = parent.get(segment) if op == 'delete' else parent.setdefault(segment, {})
            if parent is None:
                break
            if not isinstance(parent, dict):
                raise ValueError(f'Memory key {key} is not a map')
        leaf = path[-1]
        value = item.get('value', '')
        if op == 'delete':
            if parent is not None:
                parent.pop(leaf, None)
            changed[key] = None
            continue
        if op == 'increment':
            value = float(parent.get(leaf, 0)) + float(value)
            value = int(value) if value.is_integer() else value
        elif op in ('append', 'remove'):
            existing = parent.get(leaf, [])
            if not isinstance(existing, list):
                raise ValueError(f'Memory key {key} is not a list')
            value = [*existing, value] if op == 'append' else [part for part in existing if part != value]
        elif op != 'set':
            raise ValueError(f'Unknown memory operation: {op}')
        parent[leaf] = value
        changed[key] = value
    return changed


class RunMemory:
    def __init__(
        self,
        manager,
        workspace,
        workflow,
        platform,
        user_id,
        group_id,
        *,
        test=False,
        bot_uuid='',
        session_id='',
        initial=None,
    ):
        self.manager = manager
        self.workspace = workspace
        self.workflow = workflow
        self.test = test
        self.ids = {
            'user': f'{platform}:{user_id}' if platform and user_id else None,
            'group': f'{platform}:{group_id}' if platform and group_id else None,
            'workflow': workflow,
            'session': f'{bot_uuid}:{session_id}' if session_id else None,
            'bot_user': f'{bot_uuid}:{user_id}' if user_id else None,
        }
        self.values = {scope: {} for scope in ('run', *self.ids)}
        # A test conversation brings along what its earlier messages remembered.
        for scope in self.ids:
            if test and isinstance((initial or {}).get(scope), dict):
                self.values[scope] = dict(initial[scope])

    def query(self, scope):
        return sa.select(WorkflowMemory.key, WorkflowMemory.value).where(
            WorkflowMemory.workspace_uuid == self.workspace,
            WorkflowMemory.workflow_uuid == self.workflow,
            WorkflowMemory.scope == scope,
            WorkflowMemory.scope_id == self.ids[scope],
            sa.or_(WorkflowMemory.expires_at.is_(None), WorkflowMemory.expires_at > utcnow()),
        )

    async def load(self):
        if self.test:
            return
        for scope, ident in self.ids.items():
            if ident:
                rows = await self.manager.execute_async(self.query(scope))
                self.values[scope] = {row.key: json.loads(row.value) for row in rows}

    async def read(self, scope):
        """Current values of one scope; other runs may have changed the stored ones."""
        if scope != 'run' and not self.ids.get(scope):
            raise ValueError(f'No {scope} memory for this trigger')
        if scope != 'run' and not self.test:
            rows = await self.manager.execute_async(self.query(scope))
            self.values[scope] = {row.key: json.loads(row.value) for row in rows}
        return self.values[scope]

    async def write(self, scope, items, expires_at=None):
        if scope == 'run':
            return apply_items(self.values[scope], items)
        if not self.ids.get(scope):
            raise ValueError(f'No {scope} memory for this trigger')
        if self.test:
            return apply_items(self.values[scope], items)
        roots = sorted({item['key'].split('.')[0] for item in items})
        identity = dict(
            workspace_uuid=self.workspace, workflow_uuid=self.workflow, scope=scope, scope_id=self.ids[scope]
        )
        async with self.manager.tenant_write_uow(self.workspace, operation='workflow.remember') as transaction:
            # What has expired counts as never remembered.
            await transaction.execute(
                sa.delete(WorkflowMemory)
                .filter_by(**identity)
                .where(WorkflowMemory.key.in_(roots), WorkflowMemory.expires_at <= utcnow())
            )
            stored = set(
                (
                    await transaction.execute(
                        sa.select(WorkflowMemory.key).filter_by(**identity).where(WorkflowMemory.key.in_(roots))
                    )
                ).scalars()
            )
            for root in roots:
                await transaction.execute(
                    upsert_insert(self.manager, WorkflowMemory)
                    .values(**identity, key=root, value='{}')
                    .on_conflict_do_nothing()
                )
            rows = await transaction.execute(
                self.query(scope).where(WorkflowMemory.key.in_(roots)).order_by(WorkflowMemory.key).with_for_update()
            )
            values = {row.key: json.loads(row.value) for row in rows}
            for item in items:
                key = item['key']
                if '.' not in key and values.get(key) == {} and item.get('op') in ('increment', 'append', 'remove'):
                    values.pop(key)
            changed = apply_items(values, items)
            for root in roots:
                # Only deleting under a key that was never stored leaves nothing to keep.
                if root not in stored and all(
                    item.get('op') == 'delete' for item in items if item['key'].split('.')[0] == root
                ):
                    values.pop(root, None)
            for root in roots:
                row = sa.update(WorkflowMemory).filter_by(**identity, key=root)
                if root not in values:
                    await transaction.execute(sa.delete(WorkflowMemory).filter_by(**identity, key=root))
                    self.values[scope].pop(root, None)
                    continue
                await transaction.execute(
                    row.values(
                        value=json.dumps(MediaCache.redact_inline_images(values[root]), ensure_ascii=False),
                        expires_at=expires_at,
                    )
                )
        self.values[scope].update(values)
        return changed
