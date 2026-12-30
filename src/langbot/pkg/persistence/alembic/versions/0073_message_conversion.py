"""Rename the message conversion block without resetting existing thresholds."""

import sqlalchemy as sa
from alembic import op

revision = '0073_message_conversion'
down_revision = '0072_merge_assistant_approval'
branch_labels = None
depends_on = None


def rename(policy, old, new):
    if not isinstance(policy, dict) or not isinstance(policy.get('output'), dict) or old not in policy['output']:
        return policy
    output = dict(policy['output'])
    value = output.pop(old)
    if old == 'long-text-processing' and isinstance(value, dict) and value.get('strategy', 'none') != 'none':
        value = {'threshold': 1000, **value}
    if new == 'long-text-processing' and isinstance(value, dict):
        value = {key: val for key, val in value.items() if key != 'template'}
        if value.get('strategy') == 'html':
            value['strategy'] = 'image'
    output.setdefault(new, value)
    return {**policy, 'output': output}


def migrate(old, new):
    conn = op.get_bind()
    if not sa.inspect(conn).has_table('bots'):
        return
    bots = sa.Table('bots', sa.MetaData(), autoload_with=conn)
    for row in conn.execute(sa.select(bots.c.uuid, bots.c.message_policy, bots.c.event_bindings)).mappings():
        policy = rename(row['message_policy'], old, new)
        routes = [
            {**route, 'policy': rename(route['policy'], old, new)}
            if isinstance(route, dict) and 'policy' in route
            else route
            for route in row['event_bindings'] or []
        ]
        if policy != row['message_policy'] or routes != row['event_bindings']:
            conn.execute(
                bots.update().where(bots.c.uuid == row['uuid']).values(message_policy=policy, event_bindings=routes)
            )


def upgrade():
    migrate('long-text-processing', 'message-conversion')


def downgrade():
    migrate('message-conversion', 'long-text-processing')
