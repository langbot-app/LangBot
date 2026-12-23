import sqlalchemy

from .base import Base


class Webhook(Base):
    """Webhook for pushing bot events to external systems"""

    __tablename__ = 'webhooks'

    id = sqlalchemy.Column(sqlalchemy.Integer, primary_key=True, autoincrement=True)
    workspace_uuid = sqlalchemy.Column(
        sqlalchemy.String(36),
        sqlalchemy.ForeignKey('workspaces.uuid', ondelete='CASCADE'),
        nullable=False,
    )
    name = sqlalchemy.Column(sqlalchemy.String(255), nullable=False)
    url = sqlalchemy.Column(sqlalchemy.String(1024), nullable=False)
    description = sqlalchemy.Column(sqlalchemy.String(512), nullable=True, default='')
    enabled = sqlalchemy.Column(sqlalchemy.Boolean, nullable=False, default=True)
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False, server_default=sqlalchemy.func.now())
    updated_at = sqlalchemy.Column(
        sqlalchemy.DateTime,
        nullable=False,
        server_default=sqlalchemy.func.now(),
        onupdate=sqlalchemy.func.now(),
    )

    __table_args__ = (sqlalchemy.Index('ix_webhooks_workspace_name', 'workspace_uuid', 'name'),)


class SessionPushWebhook(Base):
    __tablename__ = 'session_push_webhooks'

    uuid = sqlalchemy.Column(sqlalchemy.String(36), primary_key=True)
    workspace_uuid = sqlalchemy.Column(
        sqlalchemy.String(36), sqlalchemy.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False
    )
    bot_uuid = sqlalchemy.Column(sqlalchemy.String(255), nullable=False)
    target_type = sqlalchemy.Column(sqlalchemy.String(16), nullable=False)
    target_id = sqlalchemy.Column(sqlalchemy.String(255), nullable=False)
    session_id = sqlalchemy.Column(sqlalchemy.Text)
    name = sqlalchemy.Column(sqlalchemy.String(255), nullable=False)
    token = sqlalchemy.Column(sqlalchemy.String(96), nullable=False, unique=True, index=True)
    secret = sqlalchemy.Column(sqlalchemy.String(64))
    keywords = sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    enabled = sqlalchemy.Column(sqlalchemy.Boolean, nullable=False)
    last_used_at = sqlalchemy.Column(sqlalchemy.DateTime)
    last_error = sqlalchemy.Column(sqlalchemy.Text)
    created_by = sqlalchemy.Column(sqlalchemy.String(255))
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False, server_default=sqlalchemy.func.now())
    updated_at = sqlalchemy.Column(
        sqlalchemy.DateTime, nullable=False, server_default=sqlalchemy.func.now(), onupdate=sqlalchemy.func.now()
    )

    __table_args__ = (
        sqlalchemy.ForeignKeyConstraint(
            ['workspace_uuid', 'bot_uuid'], ['bots.workspace_uuid', 'bots.uuid'], ondelete='CASCADE'
        ),
        sqlalchemy.Index('ix_session_push_workspace_bot', 'workspace_uuid', 'bot_uuid'),
    )
