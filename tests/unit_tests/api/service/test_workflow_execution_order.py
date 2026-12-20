from __future__ import annotations

from sqlalchemy.dialects import sqlite

from langbot.pkg.api.http.service.workflow import WorkflowService


class _Result:
    def all(self):
        return []

    def scalar(self):
        return 0


class _Persistence:
    def __init__(self):
        self.statements = []

    async def execute_async(self, statement):
        self.statements.append(statement)
        return _Result()


class _App:
    def __init__(self, persistence):
        self.persistence_mgr = persistence


def _compiled(statement) -> str:
    return str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={'literal_binds': True}))


async def test_execution_page_order_is_deterministic():
    """Rows sharing a start time must not move between offset pages."""
    persistence = _Persistence()
    service = WorkflowService(_App(persistence))

    await service.get_executions('workspace-uuid', 'workflow-uuid', limit=1, offset=1)

    statement = persistence.statements[-1]
    order_by = _compiled(statement).split('ORDER BY', 1)[1]
    assert 'workflow_executions.started_at DESC' in order_by
    assert 'workflow_executions.uuid' in order_by, (
        'paging on started_at alone leaves rows with equal timestamps in an unspecified '
        f'order, so offset pages can skip or repeat executions: {order_by}'
    )
