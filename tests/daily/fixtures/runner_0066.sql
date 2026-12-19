-- Subset of the 0066 SQLite schema. Frozen at 3201be20b4 (SQLAlchemy CreateTable).
-- A prior release carried remove-think on the pipeline and used v2 Runner scope keys.
CREATE TABLE workspaces (
    uuid VARCHAR(36) NOT NULL,
    instance_uuid VARCHAR(255) NOT NULL,
    name VARCHAR(255) NOT NULL,
    slug VARCHAR(255) NOT NULL,
    type VARCHAR(32) DEFAULT 'team' NOT NULL,
    status VARCHAR(32) DEFAULT 'active' NOT NULL,
    created_by_account_uuid VARCHAR(36),
    source VARCHAR(32) DEFAULT 'local' NOT NULL,
    projection_revision BIGINT DEFAULT '0' NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (uuid),
    CONSTRAINT uq_workspaces_instance_slug UNIQUE (instance_uuid, slug),
    CONSTRAINT ck_workspaces_type CHECK (type IN ('personal', 'team')),
    CONSTRAINT ck_workspaces_status CHECK (status IN ('provisioning', 'active', 'suspended', 'archived', 'deleted')),
    CONSTRAINT ck_workspaces_source CHECK (source IN ('local', 'cloud_projection')),
    FOREIGN KEY(created_by_account_uuid) REFERENCES users (uuid) ON DELETE SET NULL
);
CREATE TABLE plugin_settings (
    workspace_uuid VARCHAR(36) NOT NULL,
    plugin_author VARCHAR(255) NOT NULL,
    plugin_name VARCHAR(255) NOT NULL,
    installation_uuid VARCHAR(36) NOT NULL,
    artifact_digest VARCHAR(64) NOT NULL,
    runtime_revision INTEGER NOT NULL,
    enabled BOOLEAN NOT NULL,
    priority INTEGER NOT NULL,
    config JSON NOT NULL,
    permission_declaration JSON,
    permission_grants JSON,
    permission_snapshot JSON,
    install_source VARCHAR(255) NOT NULL,
    install_info JSON NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (workspace_uuid, plugin_author, plugin_name),
    CONSTRAINT uq_plugin_settings_installation_uuid UNIQUE (installation_uuid),
    CONSTRAINT ck_plugin_settings_runtime_revision_positive CHECK (runtime_revision >= 1),
    CONSTRAINT ck_plugin_settings_artifact_digest_length CHECK (length(artifact_digest) = 64),
    FOREIGN KEY(workspace_uuid) REFERENCES workspaces (uuid) ON DELETE CASCADE
);
CREATE TABLE legacy_pipelines (
    uuid VARCHAR(255) NOT NULL,
    workspace_uuid VARCHAR(36) NOT NULL,
    name VARCHAR(255) NOT NULL,
    description VARCHAR(255) NOT NULL,
    emoji VARCHAR(10),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    for_version VARCHAR(255) NOT NULL,
    is_default BOOLEAN NOT NULL,
    stages JSON NOT NULL,
    config JSON NOT NULL,
    extensions_preferences JSON NOT NULL,
    message_policy_backup JSON,
    PRIMARY KEY (uuid),
    CONSTRAINT uq_legacy_pipelines_workspace_uuid UNIQUE (workspace_uuid, uuid),
    UNIQUE (uuid),
    FOREIGN KEY(workspace_uuid) REFERENCES workspaces (uuid) ON DELETE CASCADE
);
CREATE TABLE runner_state (
    id INTEGER NOT NULL,
    runner_id VARCHAR(255) NOT NULL,
    binding_identity VARCHAR(255) NOT NULL,
    scope VARCHAR(50) NOT NULL,
    scope_key VARCHAR(512) NOT NULL,
    state_key VARCHAR(255) NOT NULL,
    value_json TEXT,
    bot_id VARCHAR(255),
    workspace_id VARCHAR(255),
    conversation_id VARCHAR(255),
    thread_id VARCHAR(255),
    actor_type VARCHAR(50),
    actor_id VARCHAR(255),
    subject_type VARCHAR(50),
    subject_id VARCHAR(255),
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_runner_state_scope_key_state_key UNIQUE (scope_key, state_key)
);

INSERT INTO workspaces (uuid, instance_uuid, name, slug) VALUES
    ('workspace-test', 'instance-test', 'Alpha', 'alpha'),
    ('workspace-other', 'instance-test', 'Beta', 'beta');

INSERT INTO plugin_settings (
    workspace_uuid, plugin_author, plugin_name, installation_uuid, artifact_digest,
    runtime_revision, enabled, priority, config, permission_declaration,
    permission_grants, permission_snapshot, install_source, install_info
) VALUES
    ('workspace-test', 'langbot-team', 'LocalAgent', 'install-alpha',
     'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
     3, 1, 0, '{}', '{"capabilities":["plugin_tools"]}',
     '{"capabilities":["plugin_tools"]}', '{"capabilities":["plugin_tools"]}', 'github', '{}'),
    ('workspace-other', 'langbot-team', 'LocalAgent', 'install-beta',
     'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
     7, 1, 0, '{}', '{"capabilities":["plugin_tools"]}',
     '{"capabilities":[]}', '{"capabilities":["plugin_tools"]}', 'github', '{}');

INSERT INTO legacy_pipelines (
    uuid, workspace_uuid, name, description, for_version, is_default, stages, config, extensions_preferences
) VALUES
    ('pipeline_001', 'workspace-test', 'Support', '', '4', 1, '[]',
     '{"ai":{"runner":{"id":"plugin:langbot-team/LocalAgent/default"},"runner_config":{"plugin:langbot-team/LocalAgent/default":{"remove-think":false,"timeout":25}}},"output":{"misc":{"remove-think":true}}}',
     '{}'),
    ('pipeline_002', 'workspace-other', 'Support', '', '4', 1, '[]',
     '{"ai":{"runner":{"id":"plugin:langbot-team/LocalAgent/default"},"runner_config":{"plugin:langbot-team/LocalAgent/default":{"remove-think":false,"timeout":15}}},"output":{"misc":{"remove-think":false}}}',
     '{}');

-- Generated with the legacy build_state_scope_key. Never derive these keys using the candidate.
INSERT INTO runner_state (
    runner_id, binding_identity, scope, scope_key, state_key, value_json, bot_id, workspace_id,
    conversation_id, created_at, updated_at
) VALUES
    ('plugin:langbot-team/LocalAgent/default','agent_pipeline_001_plugin:langbot-team/LocalAgent/default',
     'conversation','conversation:v2:ff25977a405086921a28a3ce935a0174dbf4fe6ef5ed973ed53ba41bb969806e',
     'external.conversation_id','"alpha-before"','bot_001','workspace-test',
     'conv_existing','2026-12-01 00:00:00','2026-12-01 00:00:00'),
    ('plugin:langbot-team/LocalAgent/default','agent_pipeline_002_plugin:langbot-team/LocalAgent/default',
     'conversation','conversation:v2:2a0a91c0f1838b82ad3d490eca7228b6c10daa5adcfe5a29e0d8b330afa4b7f3',
     'external.conversation_id','"beta-before"','bot_001','workspace-other',
     'conv_existing','2026-12-01 00:00:00','2026-12-01 00:00:00');

CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY NOT NULL);
INSERT INTO alembic_version VALUES ('0066_workflow_last_wait');
