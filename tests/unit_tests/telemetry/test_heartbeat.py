"""Unit tests for telemetry heartbeat payload (pkg/telemetry/heartbeat.py)."""

from __future__ import annotations

import json
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from unittest.mock import AsyncMock, Mock
from importlib import import_module

from langbot.pkg.alerts.service import AlertService
from langbot.pkg.core.app import Application
from langbot.pkg.persistence import heartbeat as stored
from langbot.pkg.telemetry import usage


@pytest.fixture(autouse=True)
def reset_usage(monkeypatch):
    monkeypatch.setattr(stored, '_agent_count_cache', {})
    usage._workspaces.clear()
    yield
    usage._workspaces.clear()


def get_heartbeat_module():
    return import_module('langbot.pkg.telemetry.heartbeat')


def test_workspace_created_timestamp_treats_naive_database_values_as_utc():
    heartbeat = get_heartbeat_module()
    created_at = datetime(2026, 8, 4, 0, 0, 0)
    assert heartbeat._workspace_created_timestamp(created_at) == 1785801600


async def single_payload(ap):
    (payload,) = await get_heartbeat_module().build_heartbeat_payloads(ap.heartbeat_source())
    return payload


def loaded_base(workspace, mode, engine='author/engine'):
    return SimpleNamespace(
        execution_context=SimpleNamespace(workspace_uuid=workspace),
        knowledge_base_entity=SimpleNamespace(retrieval_mode=mode),
        get_knowledge_engine_plugin_id=lambda: engine,
    )


def mode_counts(features):
    return tuple(
        features[key] for key in ('kb_full_text_count', 'kb_vector_count', 'kb_hybrid_count', 'kb_legacy_count')
    )


def make_app():
    ap = Application()
    ap.workspace_service = SimpleNamespace(
        list_active_execution_bindings=AsyncMock(return_value=[SimpleNamespace(workspace_uuid='workspace-a')])
    )
    ap.instance_config = Mock()
    ap.instance_config.data = {
        'database': {'use': 'postgresql'},
        'vdb': {'use': 'chroma'},
        'box': {'enabled': True, 'backend': 'nsjail'},
    }

    # persistence counts
    result = Mock()
    result.scalar.return_value = 3
    ap.persistence_mgr = Mock()
    ap.persistence_mgr.execute_async = AsyncMock(return_value=result)

    # box service
    ap.box_service = Mock()
    ap.box_service.enabled = True
    ap.box_service.available = False
    ap.box_service.shares_filesystem_with_box = False

    # platform manager with one enabled bot
    bot = Mock()
    bot.bot_entity = SimpleNamespace(command_settings={}, message_policy={}, event_bindings=[])
    bot.enable = True
    bot.adapter = Mock()
    bot.adapter.__class__.__name__ = 'TelegramAdapter'
    ap.platform_mgr = Mock()
    ap.platform_mgr.bots = [bot]

    # plugin connector
    ap.plugin_connector = Mock()
    ap.plugin_connector.list_plugins = AsyncMock(return_value=[{}, {}])

    # skills
    ap.skill_mgr = Mock()
    ap.skill_mgr.skills = {'a': {}, 'b': {}, 'c': {}}
    ap.skill_mgr.total_cached_skill_count.return_value = 3

    return ap


@pytest.mark.asyncio
@pytest.mark.parametrize('instance_enabled,workspace_enabled', [(True, True), (False, True), (True, False)])
@pytest.mark.parametrize('channel', ['auto', 'instance', 'space', 'off'])
async def test_alert_state_each_heartbeat(instance_enabled, workspace_enabled, channel):
    ap = make_app()
    ap.instance_config.data['alerts'] = {'enabled': instance_enabled}
    ap.alert_service = AlertService(ap)
    settings = ap.alert_service._normalize_settings(None)
    settings.update(enabled=workspace_enabled, email_channel=channel)
    ap.alert_service._settings_cache['workspace-a'] = (settings, time.monotonic())
    for _ in range(2):
        payload = await single_payload(ap)
        batch = payload['features']['usage']
        assert batch['c'] == [
            [
                'alert.state',
                {'enabled': 'yes' if instance_enabled and workspace_enabled else 'no', 'channel': channel},
                1,
            ]
        ]
        usage.ack('workspace-a', batch)


@pytest.mark.asyncio
async def test_alert_state_default_off_workspace():
    ap = make_app()
    ap.persistence_mgr.tenant_uow = None
    ap.persistence_mgr.execute_async.return_value.first.return_value = None
    ap.alert_service = AlertService(ap)
    payload = await single_payload(ap)
    assert payload['features']['usage']['c'] == [['alert.state', {'enabled': 'no', 'channel': 'auto'}, 1]]


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['missing', 'failure', 'timeout', 'disabled'])
async def test_alert_state_cannot_break_heartbeat(monkeypatch, mode):
    ap = make_app()
    ap.alert_service = None
    if mode != 'missing':
        ap.alert_service = SimpleNamespace(record_heartbeat_state=AsyncMock(side_effect=RuntimeError('unavailable')))
    if mode == 'disabled':
        ap.instance_config.data['space'] = {'disable_telemetry': True}
    if mode == 'timeout':

        async def stalled_settings(workspace_uuid):
            await asyncio.Event().wait()

        ap.alert_service.record_heartbeat_state = AsyncMock(side_effect=stalled_settings)
        real_wait_for = asyncio.wait_for

        async def short_timeout(awaitable, timeout):
            assert timeout == 1.0
            return await real_wait_for(awaitable, timeout=0.01)

        monkeypatch.setattr(get_heartbeat_module().asyncio, 'wait_for', short_timeout)
    payload = await single_payload(ap)
    assert 'usage' not in payload['features']
    if mode == 'disabled':
        ap.alert_service.record_heartbeat_state.assert_not_awaited()
    elif mode in ('failure', 'timeout'):
        ap.alert_service.record_heartbeat_state.assert_awaited_once_with('workspace-a')


class TestBuildHeartbeatPayload:
    @pytest.mark.asyncio
    async def test_payload_shape(self, monkeypatch):
        heartbeat = get_heartbeat_module()
        monkeypatch.setattr(heartbeat.constants, 'instance_id', 'instance-test')
        ap = make_app()
        payload = await single_payload(ap)

        assert ap._telemetry_default_workspace == 'workspace-a'
        assert payload['event_type'] == 'instance_heartbeat'
        assert payload['query_id'] == ''
        assert payload['workspace_uuid'] == 'workspace-a'
        assert payload['instance_id']
        assert payload['workspace_create_ts'] == 0
        assert 'instance_create_ts' in payload
        assert 'timestamp' in payload
        f = payload['features']
        assert f['database'] == 'postgresql'
        assert f['vdb'] == 'chroma'
        assert f['box'] == {
            'enabled': True,
            'available': False,
            'backend': 'nsjail',
            'shares_fs': False,
        }
        assert f['adapters'] == ['TelegramAdapter']
        assert f['bot_count'] == 1
        assert f['plugin_count'] == 2
        assert f['skill_count'] == 3
        assert f['pipeline_count'] == 3
        assert f['mcp_server_count'] == 3
        assert f['knowledge_base_count'] == 3

    @pytest.mark.asyncio
    async def test_standalone_modes_use_loaded_bases_and_keep_database_total(self):
        ap = make_app()
        bases = {
            i: loaded_base('workspace-a', mode)
            for i, mode in enumerate(('full_text', 'full_text', 'vector', 'hybrid', 'legacy', 'private-mode'))
        }
        bases[2].get_knowledge_engine_plugin_id = Mock(side_effect=RuntimeError('engine unavailable'))
        bases['other'] = loaded_base('workspace-b', 'vector', 'private/other')
        ap.rag_mgr = SimpleNamespace(knowledge_bases=bases)
        features = (await single_payload(ap))['features']
        assert mode_counts(features) == (2, 1, 1, 1)
        assert features['knowledge_base_count'] == 3
        assert features['kb_engines'] == ['author/engine']
        assert 'private-mode' not in json.dumps(features)

    @pytest.mark.asyncio
    async def test_empty_and_unavailable_knowledge_registries_are_distinct(self):
        ap = make_app()
        ap.rag_mgr = SimpleNamespace(knowledge_bases={})
        assert mode_counts((await single_payload(ap))['features']) == (0, 0, 0, 0)
        ap.rag_mgr = None
        assert mode_counts((await single_payload(ap))['features']) == (-1, -1, -1, -1)

    @pytest.mark.asyncio
    async def test_cloud_discards_partial_knowledge_snapshot(self):
        def interrupted():
            yield loaded_base('workspace-a', 'hybrid')
            raise RuntimeError('registry unavailable')

        ap = make_app()
        ap.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
        ap.workspace_service.list_active_execution_bindings.return_value = [
            SimpleNamespace(workspace_uuid='workspace-a', placement_generation=1)
        ]
        ap.platform_mgr.bots = []
        ap.pipeline_mgr = SimpleNamespace(pipelines=[])
        ap.tool_mgr = SimpleNamespace(mcp_tool_loader=SimpleNamespace(sessions={}))
        ap.plugin_connector.installation_count.return_value = 0
        ap.skill_mgr.iter_cached_skill_counts.return_value = []
        ap.rag_mgr = SimpleNamespace(knowledge_bases=SimpleNamespace(values=interrupted))
        features = (await single_payload(ap))['features']
        assert mode_counts(features) == (-1, -1, -1, -1)
        assert features['knowledge_base_count'] == -1
        assert features['kb_engines'] == []
        assert features['pipeline_count'] == 0

    @pytest.mark.asyncio
    async def test_payload_is_json_serializable(self):
        payload = await single_payload(make_app())
        json.dumps(payload)

    @pytest.mark.asyncio
    async def test_count_failure_yields_minus_one(self):
        ap = make_app()
        ap.persistence_mgr.execute_async = AsyncMock(side_effect=RuntimeError('db down'))
        payload = await single_payload(ap)
        assert payload['features']['pipeline_count'] == -1

    @pytest.mark.asyncio
    async def test_cloud_counts_loaded_registries_without_tenant_sql(self, monkeypatch):
        from langbot.pkg.plugin.connector import PluginRuntimeConnector
        from langbot.pkg.skill.manager import SkillManager

        heartbeat = get_heartbeat_module()
        monkeypatch.setattr(heartbeat.constants, 'instance_id', 'instance-test')
        ap = make_app()
        ap.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
        ap.persistence_mgr.execute_async = AsyncMock(
            side_effect=AssertionError('Cloud heartbeat must not issue per-tenant COUNTs')
        )
        workspace_a = SimpleNamespace(workspace_uuid='workspace-a')
        workspace_b = SimpleNamespace(workspace_uuid='workspace-b')
        ap.pipeline_mgr = SimpleNamespace(pipelines=[workspace_a, workspace_a])
        adapter_a = type('WorkspaceAAdapter', (), {})()
        adapter_b = type('WorkspaceBAdapter', (), {})()
        ap.platform_mgr.bots = [
            SimpleNamespace(workspace_uuid='workspace-a', enable=True, adapter=adapter_a),
            SimpleNamespace(workspace_uuid='workspace-a', enable=False, adapter=adapter_b),
            SimpleNamespace(workspace_uuid='workspace-b', enable=True, adapter=adapter_b),
        ]
        ap.tool_mgr = SimpleNamespace(
            mcp_tool_loader=SimpleNamespace(
                sessions={
                    'a': SimpleNamespace(execution_context=workspace_a, server_name='shared', enable=True),
                    'b': SimpleNamespace(execution_context=workspace_a, server_name='other', enable=False),
                    'c': SimpleNamespace(execution_context=workspace_b, server_name='shared', enable=True),
                },
            ),
        )
        kb_a = loaded_base('workspace-a', 'hybrid', 'author/a')
        kb_b = loaded_base('workspace-b', 'legacy', 'author/b')
        bases = Mock()
        bases.values.return_value = [kb_a, kb_b]
        ap.rag_mgr = SimpleNamespace(knowledge_bases=bases)
        ap.plugin_connector = PluginRuntimeConnector(ap, AsyncMock())
        ap.plugin_connector.list_plugins = AsyncMock()
        ap.plugin_connector._workspace_installations = {
            'workspace-a': {'plugin-a', 'plugin-b'},
        }
        ap.skill_mgr = SkillManager(ap)
        ap.skill_mgr._skills_by_scope = {
            ('instance-a', 'workspace-a', 1): {'skill-a': {}, 'skill-b': {}},
            ('instance-a', 'workspace-b', 1): {'skill-a': {}},
        }
        ap.skill_mgr.total_cached_skill_count = Mock()
        ap.workspace_service.list_active_execution_bindings = AsyncMock(
            return_value=[
                SimpleNamespace(workspace_uuid='workspace-a', placement_generation=7),
                SimpleNamespace(
                    workspace_uuid='workspace-b',
                    placement_generation=9,
                    workspace_created_at=datetime(2026, 8, 4, tzinfo=timezone.utc),
                ),
            ],
        )

        # Configuration aggregates are cached independently of live registries.
        for ws in ('workspace-a', 'workspace-b'):
            await stored.workspace_counts(ap.persistence_mgr, ws)
        ap.persistence_mgr.execute_async.reset_mock()
        payloads = await heartbeat.build_heartbeat_payloads(ap.heartbeat_source())

        assert [payload['workspace_uuid'] for payload in payloads] == ['workspace-a', 'workspace-b']
        assert all(payload['instance_id'] for payload in payloads)
        assert payloads[0]['workspace_create_ts'] == 0
        assert payloads[1]['workspace_create_ts'] == 1785801600
        by_workspace = {payload['workspace_uuid']: payload['features'] for payload in payloads}
        assert by_workspace['workspace-a']['pipeline_count'] == 2
        assert by_workspace['workspace-a']['mcp_server_count'] == 2
        assert by_workspace['workspace-a']['knowledge_base_count'] == 1
        assert mode_counts(by_workspace['workspace-a']) == (0, 0, 1, 0)
        assert mode_counts(by_workspace['workspace-b']) == (0, 0, 0, 1)
        assert by_workspace['workspace-a']['kb_engines'] == ['author/a']
        assert by_workspace['workspace-b']['kb_engines'] == ['author/b']
        assert by_workspace['workspace-a']['bot_count'] == 2
        assert by_workspace['workspace-a']['plugin_count'] == 2
        assert by_workspace['workspace-a']['extension_count'] == 4
        assert by_workspace['workspace-b']['plugin_count'] == 0
        assert by_workspace['workspace-b']['extension_count'] == 1
        assert by_workspace['workspace-a']['skill_count'] == 2
        assert by_workspace['workspace-a']['execution_generation'] == 7
        assert by_workspace['workspace-a']['adapters'] == ['WorkspaceAAdapter']
        assert by_workspace['workspace-b']['bot_count'] == 1
        assert by_workspace['workspace-b']['pipeline_count'] == 0
        assert by_workspace['workspace-b']['skill_count'] == 1
        assert by_workspace['workspace-b']['execution_generation'] == 9
        assert by_workspace['workspace-b']['adapters'] == ['WorkspaceBAdapter']
        assert 'workspace_resources' not in by_workspace['workspace-a']
        bases.values.assert_called_once_with()
        ap.skill_mgr.total_cached_skill_count.assert_not_called()
        ap.plugin_connector.list_plugins.assert_not_awaited()
        ap.persistence_mgr.execute_async.assert_not_awaited()
        ap.workspace_service.list_active_execution_bindings.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cloud_payload_does_not_scan_instance_bots_per_workspace(self):
        # LANG-752: every Cloud Workspace payload used to walk all instance bots
        # (O(workspaces x bots) resolve_policy calls), starving the event loop.
        heartbeat = get_heartbeat_module()
        iterations = 0

        class CountingBots(list):
            def __iter__(self):
                nonlocal iterations
                iterations += 1
                return super().__iter__()

        ap = make_app()
        ap.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
        ap.platform_mgr.bots = CountingBots([SimpleNamespace(workspace_uuid='ws-1', enable=True, adapter=object())])
        ap.pipeline_mgr = SimpleNamespace(pipelines=[])
        ap.tool_mgr = SimpleNamespace(mcp_tool_loader=SimpleNamespace(sessions={}))
        ap.rag_mgr = SimpleNamespace(knowledge_bases={})
        ap.plugin_connector.installation_count.return_value = 0
        ap.skill_mgr.iter_cached_skill_counts.return_value = []
        ap.workspace_service.list_active_execution_bindings.return_value = [
            SimpleNamespace(workspace_uuid=f'ws-{i}', placement_generation=1) for i in range(32)
        ]
        payloads = await heartbeat.build_heartbeat_payloads(ap.heartbeat_source())
        assert iterations == 1
        assert len(payloads) == 32
        assert sum(p['features']['bot_count'] for p in payloads) == 1
        assert payloads[1]['features']['bot_count'] == 1
        ap.skill_mgr.iter_cached_skill_counts.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_no_user_content_fields(self):
        """The heartbeat must never carry message content / credentials keys."""
        payload = await single_payload(make_app())
        flat = json.dumps(payload).lower()
        for forbidden in ('api_key', 'password', 'token', 'message_content'):
            assert forbidden not in flat


def test_message_policy_counts_only_count_departures_from_command_defaults():
    heartbeat = get_heartbeat_module()

    def bot(**command_settings):
        return SimpleNamespace(message_policy={}, event_bindings=[], command_settings=command_settings)

    default = heartbeat._message_policy_counts([bot()])
    # /model is off by default; a default bot has not turned any built-in off.
    assert default['builtin_disabled_bots'] == 0
    assert default['commands_disabled_bots'] == 0
    assert default['custom_prefix_bots'] == 0

    changed = heartbeat._message_policy_counts(
        [
            bot(builtin={'help': {'enabled': False}}),
            bot(builtin={'model': {'enabled': True}}),
            bot(enabled=False, prefixes=['!']),
        ]
    )
    assert changed['builtin_disabled_bots'] == 1
    assert changed['commands_disabled_bots'] == 1
    assert changed['custom_prefix_bots'] == 1
