"""Keep remove-think only in the selected Runner config.

Chats used to carry two copies: ``output.misc.remove-think`` (shown on the
Chat page) and the Runner's own ``remove-think`` (e.g. LocalAgent, hidden and
mirrored by the WebUI). Runners always sent their own value, so a drifted
pipeline switch silently did nothing (LANG-877). The Runner field is now the
only setting: a pipeline switch that was on is carried into the selected
Runner config, and the pipeline key is dropped.

Revision ID: 0067_remove_think_runner_only
Revises: 0066_workflow_last_wait
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = '0067_remove_think_runner_only'
down_revision = '0066_workflow_last_wait'
branch_labels = None
depends_on = None

# Official Runners whose config schema declares ``remove-think``.
_RUNNERS_WITH_REMOVE_THINK = frozenset(
    {
        'plugin:langbot-team/LocalAgent/default',
        'plugin:langbot-team/DifyAgent/default',
        'plugin:langbot-team/CozeAgent/default',
        'plugin:langbot-team/DashScopeAgent/default',
        'plugin:langbot-team/TboxAgent/default',
    }
)


def _json(value):
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {'true', '1', 'yes', 'on'}
    return value is True or value == 1


def _selected_runner_config(config: dict) -> dict | None:
    ai = config.get('ai')
    if not isinstance(ai, dict):
        return None
    runner = ai.get('runner')
    runner_id = runner.get('id') if isinstance(runner, dict) else None
    runner_configs = ai.get('runner_config')
    if not runner_id or not isinstance(runner_configs, dict):
        return None
    selected = runner_configs.get(runner_id)
    if not isinstance(selected, dict):
        return None
    if runner_id not in _RUNNERS_WITH_REMOVE_THINK and 'remove-think' not in selected:
        return None
    return selected


def migrate_config(config: dict) -> bool:
    """Move ``output.misc.remove-think`` into the selected Runner config in place."""
    output = config.get('output')
    misc = output.get('misc') if isinstance(output, dict) else None
    if not isinstance(misc, dict) or 'remove-think' not in misc:
        return False
    pipeline_value = misc.pop('remove-think')
    if _truthy(pipeline_value):
        selected = _selected_runner_config(config)
        if selected is not None:
            selected['remove-think'] = True
    return True


def restore_config(config: dict) -> bool:
    """Downgrade: give the pipeline back a copy of the Runner's value."""
    output = config.setdefault('output', {})
    if not isinstance(output, dict):
        return False
    misc = output.setdefault('misc', {})
    if not isinstance(misc, dict) or 'remove-think' in misc:
        return False
    selected = _selected_runner_config(config)
    misc['remove-think'] = bool(selected is not None and selected.get('remove-think') is True)
    return True


def _rewrite(transform) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('legacy_pipelines'):
        return
    columns = {column['name'] for column in inspector.get_columns('legacy_pipelines')}
    if not {'uuid', 'config'} <= columns:
        return
    wanted = [name for name in ('uuid', 'workspace_uuid', 'config') if name in columns]
    pipelines = sa.table(
        'legacy_pipelines',
        *(sa.column(name, sa.JSON() if name == 'config' else sa.String()) for name in wanted),
    )
    for row in bind.execute(sa.select(pipelines)).mappings().all():
        config = _json(row['config'])
        if not isinstance(config, dict) or not transform(config):
            continue
        condition = pipelines.c.uuid == row['uuid']
        if 'workspace_uuid' in pipelines.c:
            condition = sa.and_(condition, pipelines.c.workspace_uuid == row['workspace_uuid'])
        bind.execute(pipelines.update().where(condition).values(config=config))


def upgrade() -> None:
    _rewrite(migrate_config)


def downgrade() -> None:
    _rewrite(restore_config)
