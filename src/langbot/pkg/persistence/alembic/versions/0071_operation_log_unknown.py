"""Allow indeterminate outcomes for interrupted operations without rewriting signed records."""

import sqlalchemy as sa
from alembic import op

revision = '0071_operation_log_unknown'
down_revision = '0070_backfill_plugin_inbound'
branch_labels = None
depends_on = None

TABLE = 'workspace_operation_logs'
CHECK = 'ck_workspace_operation_logs_outcome'


def _set_outcome_check(*, allow_unknown: bool) -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(TABLE):
        return

    # Fresh installations create the current ORM schema before running migrations.
    checks = {c['name']: c['sqltext'] for c in inspector.get_check_constraints(TABLE)}
    if CHECK in checks and ("'unknown'" in checks[CHECK]) == allow_unknown:
        return

    if not allow_unknown:
        # Outcome is part of the audit hash chain. Refuse a lossy downgrade before
        # SQLite starts a batch copy. PostgreSQL also validates rows hidden by RLS.
        if conn.execute(sa.text("SELECT 1 FROM workspace_operation_logs WHERE outcome = 'unknown' LIMIT 1")).first():
            raise RuntimeError('Cannot downgrade while operation logs contain unknown outcomes')

    condition = (
        "outcome IN ('ok', 'denied', 'error', 'unknown')" if allow_unknown else "outcome IN ('ok', 'denied', 'error')"
    )
    # A partial SQLite upgrade can precede ORM creation of the parent workspaces
    # table. Keep the foreign key definition without reflecting its target.
    with op.batch_alter_table(TABLE, reflect_kwargs={'resolve_fks': False}) as batch:
        if CHECK in checks:
            batch.drop_constraint(CHECK, type_='check')
        batch.create_check_constraint(CHECK, condition)


def upgrade() -> None:
    _set_outcome_check(allow_unknown=True)


def downgrade() -> None:
    _set_outcome_check(allow_unknown=False)
