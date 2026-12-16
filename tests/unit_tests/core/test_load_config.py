"""Unit tests for core stages load_config _apply_env_overrides_to_config.

Tests cover:
- Environment variable parsing and path conversion
- Type conversion (bool, int, float, string)
- List handling (comma-separated)
- Dict type skipping
- Missing key creation
"""

from __future__ import annotations

import os
from unittest.mock import patch
from importlib import import_module

import pytest


def get_load_config_module():
    """Lazy import to avoid circular import issues."""
    return import_module('langbot.pkg.core.stages.load_config')


def test_stdio_default_follows_box_backend_after_env_overrides():
    from types import SimpleNamespace
    from langbot.pkg.provider.tools.loaders.mcp_policy import stdio_mcp_enabled

    module = get_load_config_module()
    cfg = module._complete_runtime_policy_defaults({'box': {'backend': 'docker'}})
    ap = SimpleNamespace(instance_config=SimpleNamespace(data=cfg))
    with patch.dict(os.environ, {'BOX__BACKEND': 'opensandbox'}, clear=True):
        module._apply_env_overrides_to_config(cfg)
    assert 'enabled' not in cfg['mcp']['stdio']
    assert not stdio_mcp_enabled(ap)
    with patch.dict(os.environ, {'MCP__STDIO__ENABLED': 'true'}, clear=True):
        module._apply_env_overrides_to_config(cfg)
    assert cfg['mcp']['stdio']['enabled'] is True
    assert stdio_mcp_enabled(ap)


def test_content_defaults_preserve_old_config_and_explicit_choices():
    module = get_load_config_module()
    complete = module._complete_content_defaults
    old = complete({})
    assert old['skills']['persistence'] == 'filesystem'
    assert old['storage']['use'] == 'local'
    assert 'file_transfer_mode' not in old['box']
    assert 'workspace_mode' not in old['box']
    current = complete(
        {
            'skills': {'persistence': 'database'},
            'storage': {'use': 'persistent'},
            'box': {
                'file_transfer_mode': 'legacy',
                'workspace_mode': 'shared',
                'local_mounts': {'corpus': {'path': '/tmp'}},
                'local': {
                    'host_root': './data/box',
                    'default_workspace': 'default',
                    'allowed_mount_roots': ['./data/box'],
                    'skills_root': 'skills',
                    'profile': 'offline',
                },
            },
        }
    )
    assert current['skills']['persistence'] == 'database'
    assert current['storage']['use'] == 'persistent'
    warned = module._warn_and_ignore_deprecated_box_config(current)
    assert set(warned) == {
        'box.file_transfer_mode',
        'box.workspace_mode',
        'box.local_mounts',
        'box.local.host_root',
        'box.local.default_workspace',
        'box.local.allowed_mount_roots',
        'box.local.skills_root',
    }
    assert 'file_transfer_mode' not in current['box']
    assert 'workspace_mode' not in current['box']
    assert 'local_mounts' not in current['box']
    assert current['box']['local'] == {'profile': 'offline'}


def test_required_migration_source_env_remains_boolean():
    module = get_load_config_module()
    with patch.dict(os.environ, {'SKILLS__MIGRATION__REQUIRE_SOURCE': 'true'}, clear=True):
        config = module._apply_env_overrides_to_config(module._complete_content_defaults({}))
    assert config['skills']['migration']['require_source'] is True


@pytest.mark.parametrize(
    'persisted,expected',
    [
        ('true', True),
        ('YES', True),
        (' On ', True),
        ('1', True),
        ('false', False),
        ('No', False),
        (' off ', False),
        ('0', False),
        ('unknown', 'unknown'),
    ],
)
def test_sqlite_queue_normalizes_previously_persisted_aliases(persisted, expected):
    sqlite = {'experimental_write_queue': persisted}
    with patch.dict(os.environ, {}, clear=True):
        get_load_config_module()._apply_env_overrides_to_config({'database': {'sqlite': sqlite}})
    assert type(sqlite['experimental_write_queue']) is type(expected)
    assert sqlite['experimental_write_queue'] == expected


class TestApplyEnvOverridesToConfig:
    """Tests for _apply_env_overrides_to_config function."""

    def test_override_string_value(self):
        """Test overriding an existing string config value."""
        load_config = get_load_config_module()

        cfg = {'system': {'name': 'default'}}
        env = {'SYSTEM__NAME': 'custom_name'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['name'] == 'custom_name'

    def test_override_log_never_prints_secret_value(self, capsys):
        """Environment-backed credentials must not be copied into logs."""
        load_config = get_load_config_module()

        secret = 'database-password-that-must-not-leak'
        cfg = {'database': {'postgresql': {'password': ''}}}
        env = {'DATABASE__POSTGRESQL__PASSWORD': secret}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        captured = capsys.readouterr().out
        assert result['database']['postgresql']['password'] == secret
        assert 'DATABASE__POSTGRESQL__PASSWORD' in captured
        assert secret not in captured

    def test_override_int_value(self):
        """Test overriding an int value with proper conversion."""
        load_config = get_load_config_module()

        cfg = {'concurrency': {'pipeline': 5}}
        env = {'CONCURRENCY__PIPELINE': '10'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['concurrency']['pipeline'] == 10
        assert isinstance(result['concurrency']['pipeline'], int)

    def test_pool_defaults_remain_unset_until_deployment_is_known(self):
        load_config = get_load_config_module()
        cfg = load_config._complete_runtime_policy_defaults({})
        pg = cfg['database']['postgresql']
        assert 'pool_size' not in pg and 'max_overflow' not in pg
        env = {'DATABASE__POSTGRESQL__POOL_SIZE': '16', 'DATABASE__POSTGRESQL__MAX_OVERFLOW': '0'}
        with patch.dict(os.environ, env, clear=True):
            load_config._apply_env_overrides_to_config(cfg)
        assert pg['pool_size'] == 16 and pg['max_overflow'] == 0

    def test_cloud_directory_limit_override_keeps_integer_type_on_upgraded_config(self):
        load_config = get_load_config_module()
        cfg = load_config._complete_runtime_policy_defaults({})

        with patch.dict(
            os.environ,
            {'CLOUD__DIRECTORY__MAX_ACTIVE_WORKSPACES': '250'},
            clear=True,
        ):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['cloud']['directory']['max_active_workspaces'] == 250
        assert isinstance(result['cloud']['directory']['max_active_workspaces'], int)

    def test_override_int_value_invalid_conversion(self):
        """Test that invalid int conversion keeps string value."""
        load_config = get_load_config_module()

        cfg = {'concurrency': {'pipeline': 5}}
        env = {'CONCURRENCY__PIPELINE': 'not_a_number'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        # Falls back to string when conversion fails
        assert result['concurrency']['pipeline'] == 'not_a_number'

    def test_override_bool_value_true(self):
        """Test overriding bool value with 'true' string."""
        load_config = get_load_config_module()

        cfg = {'system': {'enable': False}}
        env = {'SYSTEM__ENABLE': 'true'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['enable'] is True

    def test_override_bool_value_false(self):
        """Test overriding bool value with 'false' string."""
        load_config = get_load_config_module()

        cfg = {'system': {'enable': True}}
        env = {'SYSTEM__ENABLE': 'false'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['enable'] is False

    def test_override_bool_value_various_true_forms(self):
        """Test that '1', 'yes', 'on' are treated as true."""
        load_config = get_load_config_module()

        for true_val in ['1', 'yes', 'on', 'TRUE']:
            cfg = {'system': {'flag': False}}
            env = {'SYSTEM__FLAG': true_val}
            with patch.dict(os.environ, env, clear=True):
                result = load_config._apply_env_overrides_to_config(cfg)
                assert result['system']['flag'] is True

    def test_override_float_value(self):
        """Test overriding float value with proper conversion."""
        load_config = get_load_config_module()

        cfg = {'system': {'timeout': 1.5}}
        env = {'SYSTEM__TIMEOUT': '2.5'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['timeout'] == 2.5
        assert isinstance(result['system']['timeout'], float)

    def test_override_list_value(self):
        """Test that comma-separated string converts to list."""
        load_config = get_load_config_module()

        cfg = {'system': {'disabled_adapters': ['adapter1']}}
        env = {'SYSTEM__DISABLED_ADAPTERS': 'aiocqhttp,dingtalk,telegram'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['disabled_adapters'] == ['aiocqhttp', 'dingtalk', 'telegram']

    def test_override_integer_list_preserves_item_type(self):
        """Comma-separated overrides inherit the existing list item type."""
        load_config = get_load_config_module()

        cfg = {'vdb': {'pgvector': {'allowed_dimensions': [384, 512]}}}
        env = {'VDB__PGVECTOR__ALLOWED_DIMENSIONS': '384,512,768'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['vdb']['pgvector']['allowed_dimensions'] == [384, 512, 768]
        assert all(isinstance(item, int) for item in result['vdb']['pgvector']['allowed_dimensions'])

    def test_override_list_value_empty_items(self):
        """Test that empty items in comma-separated list are filtered."""
        load_config = get_load_config_module()

        cfg = {'system': {'disabled_adapters': []}}
        env = {'SYSTEM__DISABLED_ADAPTERS': 'a,,b,,,c'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        # Empty items should be filtered out
        assert result['system']['disabled_adapters'] == ['a', 'b', 'c']

    def test_skip_dict_type_override(self):
        """Test that dict type values are skipped."""
        load_config = get_load_config_module()

        cfg = {'plugin': {'settings': {'nested': 'value'}}}
        env = {'PLUGIN__SETTINGS': 'should_not_apply'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        # Dict type should not be overridden
        assert result['plugin']['settings'] == {'nested': 'value'}

    def test_create_new_key_when_missing(self):
        """Test that missing keys are created as strings."""
        load_config = get_load_config_module()

        cfg = {'system': {}}
        env = {'SYSTEM__NEW_KEY': 'new_value'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['new_key'] == 'new_value'

    def test_create_nested_path(self):
        """Test that intermediate dict is created for nested path."""
        load_config = get_load_config_module()

        cfg = {}
        env = {'NEW__SECTION__KEY': 'value'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['new']['section']['key'] == 'value'

    def test_skip_non_uppercase_env_vars(self):
        """Test that non-uppercase env vars are skipped."""
        load_config = get_load_config_module()

        cfg = {'system': {'name': 'default'}}
        env = {'system__name': 'should_not_apply'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['name'] == 'default'

    def test_skip_env_vars_without_double_underscore(self):
        """Test that env vars without __ are skipped."""
        load_config = get_load_config_module()

        cfg = {'system': {'name': 'default'}}
        env = {'SYSTEMNAME': 'should_not_apply'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result == {'system': {'name': 'default'}}

    def test_skip_env_vars_with_empty_path_segments(self, capsys):
        """Platform variables such as __CF_USER_TEXT_ENCODING are not config."""
        load_config = get_load_config_module()

        cfg = {'system': {'name': 'default'}}
        env = {'__CF_USER_TEXT_ENCODING': '0x1F5:0x0:0x64'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result == {'system': {'name': 'default'}}
        assert capsys.readouterr().out == ''

    def test_nested_config_path(self):
        """Test overriding deeply nested config."""
        load_config = get_load_config_module()

        cfg = {'level1': {'level2': {'level3': 'original'}}}
        env = {'LEVEL1__LEVEL2__LEVEL3': 'overridden'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['level1']['level2']['level3'] == 'overridden'

    def test_non_dict_current_breaks(self):
        """Test that path navigation stops when current is not dict."""
        load_config = get_load_config_module()

        cfg = {'system': 'not_a_dict'}
        env = {'SYSTEM__NAME': 'should_not_apply'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        # Should remain unchanged since 'system' is not a dict
        assert result == {'system': 'not_a_dict'}

    def test_empty_config(self):
        """Test that empty config dict is handled."""
        load_config = get_load_config_module()

        cfg = {}
        env = {'SOME__KEY': 'value'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['some']['key'] == 'value'

    def test_no_matching_env_vars(self):
        """Test that config is unchanged when no matching env vars."""
        load_config = get_load_config_module()

        cfg = {'system': {'name': 'default'}}
        env = {'OTHER_VAR': 'value'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result == {'system': {'name': 'default'}}

    def test_multiple_env_vars_override(self):
        """Test multiple env vars applied in order."""
        load_config = get_load_config_module()

        cfg = {'system': {'name': 'default', 'enable': True}, 'concurrency': {'pipeline': 5}}
        env = {'SYSTEM__NAME': 'custom', 'SYSTEM__ENABLE': 'false', 'CONCURRENCY__PIPELINE': '10'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['system']['name'] == 'custom'
        assert result['system']['enable'] is False
        assert result['concurrency']['pipeline'] == 10

    def test_plugin_worker_and_stdio_policy_native_env_overrides(self):
        load_config = get_load_config_module()
        cfg = {
            'plugin': {
                'connect_timeout_seconds': 30.0,
                'worker': {
                    'max_cpus': 1.0,
                    'max_memory_mb': 512,
                    'max_pids': 128,
                    'max_open_files': 256,
                    'max_file_size_mb': 512,
                    'max_concurrent_restarts': 1,
                    'restart_failure_threshold': 8,
                    'restart_failure_window_seconds': 30.0,
                    'restart_circuit_open_seconds': 60.0,
                },
            },
            'mcp': {'stdio': {'enabled': True}},
        }
        env = {
            'PLUGIN__CONNECT_TIMEOUT_SECONDS': '180',
            'PLUGIN__WORKER__MAX_CPUS': '2.5',
            'PLUGIN__WORKER__MAX_MEMORY_MB': '1024',
            'PLUGIN__WORKER__MAX_PIDS': '64',
            'PLUGIN__WORKER__MAX_OPEN_FILES': '128',
            'PLUGIN__WORKER__MAX_FILE_SIZE_MB': '256',
            'PLUGIN__WORKER__MAX_CONCURRENT_RESTARTS': '2',
            'PLUGIN__WORKER__RESTART_FAILURE_THRESHOLD': '12',
            'PLUGIN__WORKER__RESTART_FAILURE_WINDOW_SECONDS': '45.5',
            'PLUGIN__WORKER__RESTART_CIRCUIT_OPEN_SECONDS': '90.0',
            'MCP__STDIO__ENABLED': 'false',
        }

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['plugin']['connect_timeout_seconds'] == 180.0
        assert result['plugin']['worker'] == {
            'max_cpus': 2.5,
            'max_memory_mb': 1024,
            'max_pids': 64,
            'max_open_files': 128,
            'max_file_size_mb': 256,
            'max_concurrent_restarts': 2,
            'restart_failure_threshold': 12,
            'restart_failure_window_seconds': 45.5,
            'restart_circuit_open_seconds': 90.0,
        }
        assert result['mcp']['stdio']['enabled'] is False

    def test_runtime_policy_defaults_preserve_env_types_for_upgraded_config(self):
        load_config = get_load_config_module()
        cfg = {'plugin': {'enable': True}}

        completed = load_config._complete_runtime_policy_defaults(cfg)
        with patch.dict(
            os.environ,
            {
                'PLUGIN__WORKER__MAX_MEMORY_MB': '768',
                'MCP__STDIO__ENABLED': 'false',
                'SYSTEM__BLOCKING_EXECUTOR__MAX_WORKERS': '12',
                'SYSTEM__BLOCKING_EXECUTOR__MAX_PENDING': '256',
                'SYSTEM__BLOCKING_EXECUTOR__MAX_INFLIGHT_PER_SCOPE': '3',
            },
            clear=True,
        ):
            result = load_config._apply_env_overrides_to_config(completed)

        assert result['system']['blocking_executor'] == {
            'max_workers': 12,
            'max_pending': 256,
            'max_inflight_per_scope': 3,
        }
        assert isinstance(
            result['system']['blocking_executor']['max_workers'],
            int,
        )
        assert result['plugin']['worker']['max_memory_mb'] == 768
        assert isinstance(result['plugin']['worker']['max_memory_mb'], int)
        assert result['mcp']['stdio']['enabled'] is False

    def test_runtime_policy_defaults_add_typed_plugin_connect_timeout(self):
        load_config = get_load_config_module()

        completed = load_config._complete_runtime_policy_defaults({'plugin': {'enable': True}})

        assert completed['plugin']['connect_timeout_seconds'] == 180.0
        assert isinstance(completed['plugin']['connect_timeout_seconds'], float)

    def test_webhook_prefix_override(self):
        """Test overriding webhook_prefix via environment variable."""
        load_config = get_load_config_module()

        cfg = {'api': {'port': 5300, 'webhook_prefix': 'http://127.0.0.1:5300', 'extra_webhook_prefix': ''}}
        env = {'API__WEBHOOK_PREFIX': 'https://example.com:8080'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['api']['webhook_prefix'] == 'https://example.com:8080'

    def test_extra_webhook_prefix_override(self):
        """Test overriding extra_webhook_prefix via environment variable."""
        load_config = get_load_config_module()

        cfg = {'api': {'port': 5300, 'webhook_prefix': 'http://127.0.0.1:5300', 'extra_webhook_prefix': ''}}
        env = {'API__EXTRA_WEBHOOK_PREFIX': 'https://extra.example.com'}

        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['api']['extra_webhook_prefix'] == 'https://extra.example.com'


class TestCertificationKeyRingEnv:
    def test_applies_string_key_mapping_from_strict_json(self):
        load_config = get_load_config_module()
        cfg = load_config._complete_runtime_policy_defaults({})
        with patch.dict(
            os.environ,
            {'PLUGIN__CERTIFICATION__TRUSTED_PUBLIC_KEYS_JSON': '{"ed25519:issuer":"YWJj"}'},
            clear=True,
        ):
            result = load_config._apply_certification_key_ring_env(cfg)
        assert result['plugin']['certification']['trusted_public_keys'] == {'ed25519:issuer': 'YWJj'}

    def test_rejects_malformed_or_non_mapping_key_ring(self):
        load_config = get_load_config_module()
        for value in ('not-json', '[]', '{"":"YWJj"}', '{"ed25519:issuer": 1}'):
            cfg = load_config._complete_runtime_policy_defaults({})
            with patch.dict(os.environ, {'PLUGIN__CERTIFICATION__TRUSTED_PUBLIC_KEYS_JSON': value}, clear=True):
                try:
                    load_config._apply_certification_key_ring_env(cfg)
                except ValueError:
                    continue
            raise AssertionError(f'invalid certification key ring was accepted: {value!r}')


class TestEmailConfigMigration:
    """workspace.invitations.email moved to the shared top-level email section."""

    def test_legacy_section_moves_to_top_level(self):
        from langbot.pkg.notification.email import migrate_email_config

        cfg = {
            'workspace': {
                'invitations': {
                    'public_web_url': 'https://cloud.example',
                    'email': {
                        'provider': 'resend',
                        'from': 'LangBot <noreply@example.com>',
                        'resend': {'api_key': 're_secret'},
                    },
                }
            }
        }

        assert migrate_email_config(cfg) is True
        assert 'email' not in cfg['workspace']['invitations']
        assert cfg['workspace']['invitations']['public_web_url'] == 'https://cloud.example'
        assert cfg['email']['provider'] == 'resend'
        assert cfg['email']['resend']['api_key'] == 're_secret'
        # Typed defaults exist so EMAIL__SMTP__PORT keeps an int type.
        assert cfg['email']['smtp']['port'] == 587
        assert migrate_email_config(cfg) is False

    def test_configured_new_section_wins_over_legacy(self):
        from langbot.pkg.notification.email import migrate_email_config

        cfg = {
            'email': {'provider': 'smtp', 'from': 'a@example.com', 'smtp': {'host': 'smtp.example.com'}},
            'workspace': {'invitations': {'email': {'provider': 'resend', 'from': 'b@example.com'}}},
        }
        migrate_email_config(cfg)
        assert cfg['email']['provider'] == 'smtp'
        assert 'email' not in cfg['workspace']['invitations']

    def test_legacy_env_names_alias_new_ones_without_recreating_legacy_keys(self):
        load_config = get_load_config_module()
        from langbot.pkg.notification.email import migrate_email_config

        cfg = {'workspace': {'invitations': {}}}
        migrate_email_config(cfg)
        env = {
            'WORKSPACE__INVITATIONS__EMAIL__PROVIDER': 'smtp',
            'WORKSPACE__INVITATIONS__EMAIL__SMTP__PORT': '2525',
            'WORKSPACE__INVITATIONS__EMAIL__FROM': 'legacy@example.com',
            'EMAIL__FROM': 'new@example.com',
        }
        with patch.dict(os.environ, env, clear=True):
            result = load_config._apply_env_overrides_to_config(cfg)

        assert result['email']['provider'] == 'smtp'
        assert result['email']['smtp']['port'] == 2525
        assert result['email']['from'] == 'new@example.com'
        assert 'email' not in result['workspace']['invitations']
