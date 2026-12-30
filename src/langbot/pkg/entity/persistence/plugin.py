import hashlib
import uuid

import sqlalchemy

from .base import Base


def config_revision(installation_uuid: str, runtime_revision: int) -> str:
    """A new installation must not inherit the previous installation's edit version."""
    return f'{installation_uuid}:{runtime_revision}'


# The package and its configuration remain available for rollback and
# per-workspace vision defaults. It is no longer a runnable installation.
GENERAL_PARSERS = ('langbot-team', 'GeneralParsers')


def is_retired_parser(setting) -> bool:
    return (setting.plugin_author, setting.plugin_name) == GENERAL_PARSERS


class PluginSetting(Base):
    """Plugin setting"""

    __tablename__ = 'plugin_settings'

    workspace_uuid = sqlalchemy.Column(
        sqlalchemy.String(36),
        sqlalchemy.ForeignKey('workspaces.uuid', ondelete='CASCADE'),
        primary_key=True,
    )
    plugin_author = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True)
    plugin_name = sqlalchemy.Column(sqlalchemy.String(255), primary_key=True)
    installation_uuid = sqlalchemy.Column(
        sqlalchemy.String(36),
        nullable=False,
        default=lambda: str(uuid.uuid4()),
    )
    artifact_digest = sqlalchemy.Column(
        sqlalchemy.String(64),
        nullable=False,
        default=lambda: hashlib.sha256(f'pending:{uuid.uuid4()}'.encode()).hexdigest(),
    )
    runtime_revision = sqlalchemy.Column(sqlalchemy.Integer, nullable=False, default=1)
    tombstoned_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=True)
    tombstone_reason = sqlalchemy.Column(sqlalchemy.String(64), nullable=True)
    tombstone_idle_days = sqlalchemy.Column(sqlalchemy.Integer, nullable=True)
    enabled = sqlalchemy.Column(sqlalchemy.Boolean, nullable=False, default=True)
    priority = sqlalchemy.Column(sqlalchemy.Integer, nullable=False, default=0)
    config = sqlalchemy.Column(sqlalchemy.JSON, nullable=False, default=dict)
    permission_declaration = sqlalchemy.Column(sqlalchemy.JSON, nullable=True)
    permission_grants = sqlalchemy.Column(sqlalchemy.JSON, nullable=True)
    permission_snapshot = sqlalchemy.Column(sqlalchemy.JSON, nullable=True)
    install_source = sqlalchemy.Column(sqlalchemy.String(255), nullable=False, default='github')
    install_info = sqlalchemy.Column(sqlalchemy.JSON, nullable=False, default=dict)
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False, server_default=sqlalchemy.func.now())
    updated_at = sqlalchemy.Column(
        sqlalchemy.DateTime,
        nullable=False,
        server_default=sqlalchemy.func.now(),
        onupdate=sqlalchemy.func.now(),
    )

    __table_args__ = (
        sqlalchemy.UniqueConstraint('installation_uuid', name='uq_plugin_settings_installation_uuid'),
        sqlalchemy.CheckConstraint('runtime_revision >= 1', name='ck_plugin_settings_runtime_revision_positive'),
        sqlalchemy.CheckConstraint('length(artifact_digest) = 64', name='ck_plugin_settings_artifact_digest_length'),
        sqlalchemy.Index('ix_plugin_settings_workspace_enabled', 'workspace_uuid', 'enabled'),
        sqlalchemy.Index(
            'ix_plugin_settings_workspace_installation',
            'workspace_uuid',
            'installation_uuid',
            unique=True,
        ),
    )
