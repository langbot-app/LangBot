"""Tests for agent runner registry."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner.registry import RunnerRegistry
from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.agent.runner.errors import RunnerNotFoundError
from langbot.pkg.api.http.context import ExecutionContext


TEST_CONTEXT = ExecutionContext(
    instance_uuid='instance-test',
    workspace_uuid='workspace-test',
    placement_generation=1,
)


class FakeApplication:
    """Fake Application for testing."""

    def __init__(self):
        class FakeLogger:
            def info(self, msg):
                pass

            def debug(self, msg):
                pass

            def warning(self, msg):
                pass

            def error(self, msg):
                pass

        self.logger = FakeLogger()

        class FakePluginConnector:
            is_enable_plugin = True

            async def wait_for_runner_plugin(self, plugin_author, plugin_name):
                raise ValueError('The Runner plugin is not installed in this Workspace. Open Plugins to install it.')

            async def require_workspace_context(self, context):
                return context

            async def list_runners(self, bound_plugins=None):
                # Return sample runner data
                return [
                    {
                        'plugin_author': 'langbot-team',
                        'plugin_name': 'LocalAgent',
                        'runner_name': 'default',
                        'manifest': {
                            'id': 'plugin:langbot-team/LocalAgent/default',
                            'name': 'default',
                            'label': {'en_US': 'Local Agent'},
                            'usages': ['agent'],
                            'capabilities': {'streaming': True},
                            'permissions': {},
                            'config_schema': [],
                        },
                    },
                    {
                        'plugin_author': 'alice',
                        'plugin_name': 'my-agent',
                        'runner_name': 'custom',
                        'manifest': {
                            'id': 'plugin:alice/my-agent/custom',
                            'name': 'custom',
                            'label': {'en_US': 'Custom Agent'},
                            'usages': ['agent'],
                            'capabilities': {},
                            'permissions': {},
                            'config_schema': [{'name': 'param1', 'type': 'string'}],
                        },
                    },
                    # Invalid runner - wrong kind
                    {
                        'plugin_author': 'bad',
                        'plugin_name': 'wrong-kind',
                        'runner_name': 'default',
                        'manifest': {
                            'kind': 'Tool',  # Wrong kind
                            'metadata': {},
                            'spec': {},
                        },
                    },
                    # Invalid runner - missing name
                    {
                        'plugin_author': 'bad',
                        'plugin_name': 'missing-name',
                        'runner_name': 'default',
                        'manifest': {
                            'kind': 'Runner',
                            'metadata': {},  # No name
                            'spec': {},
                        },
                    },
                ]

        self.plugin_connector = FakePluginConnector()


class TestRegistryDiscovery:
    """Tests for runner discovery."""

    @pytest.mark.asyncio
    async def test_discover_valid_runners(self):
        """Discover valid runners from plugin runtime."""
        ap = FakeApplication()
        registry = RunnerRegistry(ap)

        runners = await registry.list_runners(TEST_CONTEXT, use_cache=False)

        # Should find 2 valid runners (langbot-team/LocalAgent and alice/my-agent)
        assert len(runners) == 2

        ids = [r.id for r in runners]
        assert 'plugin:langbot-team/LocalAgent/default' in ids
        assert 'plugin:alice/my-agent/custom' in ids

    @pytest.mark.asyncio
    async def test_discover_caches_results(self):
        """Discovery should cache results."""
        ap = FakeApplication()
        ap.plugin_connector.list_runners = AsyncMock(wraps=ap.plugin_connector.list_runners)
        registry = RunnerRegistry(ap)

        # First discovery
        runners1 = await registry.list_runners(TEST_CONTEXT, use_cache=True)

        # Second call should use cache
        runners2 = await registry.list_runners(TEST_CONTEXT, use_cache=True)

        assert registry._cache is not None
        assert len(runners1) == len(runners2)
        ap.plugin_connector.list_runners.assert_awaited_once()
        assert [runner.id for runner in runners2] == [
            'plugin:langbot-team/LocalAgent/default',
            'plugin:alice/my-agent/custom',
        ]

    @pytest.mark.asyncio
    async def test_discover_handles_plugin_disabled(self):
        """Discovery returns empty when plugin system disabled."""
        ap = FakeApplication()
        ap.plugin_connector.is_enable_plugin = False
        registry = RunnerRegistry(ap)

        runners = await registry.list_runners(TEST_CONTEXT, use_cache=False)

        assert runners == []

    @pytest.mark.asyncio
    async def test_cache_not_polluted_by_bound_plugins(self):
        """Cache should contain ALL runners, not filtered by bound_plugins.

        Regression test: get(bound_plugins=["a/b"]) should not pollute cache,
        so subsequent list_runners(bound_plugins=None) should return all runners.
        """
        ap = FakeApplication()
        registry = RunnerRegistry(ap)

        # First: get with bound_plugins filter (should not pollute cache)
        descriptor = await registry.get(
            TEST_CONTEXT,
            'plugin:langbot-team/LocalAgent/default',
            bound_plugins=['langbot-team/LocalAgent'],
        )
        assert descriptor.id == 'plugin:langbot-team/LocalAgent/default'

        # Cache should contain ALL runners (both langbot and alice)
        scoped_cache = registry._cache[('instance-test', 'workspace-test', 1)]
        assert len(scoped_cache) == 2
        assert 'plugin:langbot-team/LocalAgent/default' in scoped_cache
        assert 'plugin:alice/my-agent/custom' in scoped_cache

        # Second: list_runners without filter should return ALL runners
        all_runners = await registry.list_runners(TEST_CONTEXT, bound_plugins=None, use_cache=True)
        assert len(all_runners) == 2  # Both runners returned

        # Third: list_runners with different filter should work correctly
        alice_runners = await registry.list_runners(
            TEST_CONTEXT,
            bound_plugins=['alice/my-agent'],
            use_cache=True,
        )
        assert len(alice_runners) == 1
        assert alice_runners[0].id == 'plugin:alice/my-agent/custom'


class TestRegistryGet:
    """Tests for getting specific runner."""

    async def test_get_waits_then_rediscovers_without_widening_extensions(self):
        ap = FakeApplication()
        entries = await ap.plugin_connector.list_runners()
        ap.plugin_connector.list_runners = AsyncMock(side_effect=[[], [], entries])
        ap.plugin_connector.wait_for_runner_plugin = AsyncMock()
        descriptor = await RunnerRegistry(ap).get(
            TEST_CONTEXT, 'plugin:langbot-team/LocalAgent/default', bound_plugins=[]
        )
        assert descriptor.plugin_name == 'LocalAgent'
        ap.plugin_connector.wait_for_runner_plugin.assert_awaited_once_with('langbot-team', 'LocalAgent')

    async def test_get_preserves_startup_failure_detail(self):
        ap = FakeApplication()
        ap.plugin_connector.list_runners = AsyncMock(return_value=[])
        ap.plugin_connector.wait_for_runner_plugin = AsyncMock(
            side_effect=RuntimeError('dependency installation failed')
        )
        with pytest.raises(RunnerNotFoundError, match='dependency installation failed'):
            await RunnerRegistry(ap).get(TEST_CONTEXT, 'plugin:langbot-team/LocalAgent/default')

    async def test_initialized_plugin_missing_component_has_configuration_hint(self):
        ap = FakeApplication()
        ap.plugin_connector.list_runners = AsyncMock(return_value=[])
        ap.plugin_connector.wait_for_runner_plugin = AsyncMock()
        with pytest.raises(RunnerNotFoundError, match='pipeline AI settings'):
            await RunnerRegistry(ap).get(TEST_CONTEXT, 'plugin:langbot-team/LocalAgent/default')

    @pytest.mark.asyncio
    async def test_get_existing_runner(self):
        """Get existing runner by ID."""
        ap = FakeApplication()
        registry = RunnerRegistry(ap)

        descriptor = await registry.get(
            TEST_CONTEXT,
            'plugin:langbot-team/LocalAgent/default',
        )

        assert descriptor.id == 'plugin:langbot-team/LocalAgent/default'
        assert descriptor.plugin_author == 'langbot-team'
        assert descriptor.plugin_name == 'LocalAgent'
        assert descriptor.runner_name == 'default'

    @pytest.mark.asyncio
    async def test_get_nonexistent_runner(self):
        """Get nonexistent runner raises RunnerNotFoundError."""
        ap = FakeApplication()
        registry = RunnerRegistry(ap)

        with pytest.raises(RunnerNotFoundError) as exc_info:
            await registry.get(TEST_CONTEXT, 'plugin:notexist/unknown/default')

        assert exc_info.value.runner_id == 'plugin:notexist/unknown/default'

    @pytest.mark.asyncio
    async def test_get_refreshes_partial_startup_cache_on_miss(self):
        """A runner initialized after early discovery should become available."""
        ap = FakeApplication()
        ap.plugin_connector.list_runners = AsyncMock(
            side_effect=ap.plugin_connector.list_runners,
        )
        registry = RunnerRegistry(ap)

        await registry.list_runners(TEST_CONTEXT)
        cache = registry._cache[('instance-test', 'workspace-test', 1)]
        cache.pop('plugin:alice/my-agent/custom')

        descriptor = await registry.get(
            TEST_CONTEXT,
            'plugin:alice/my-agent/custom',
        )

        assert descriptor.id == 'plugin:alice/my-agent/custom'
        assert ap.plugin_connector.list_runners.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize('plugins', [None, [], ['langbot-team/LocalAgent']])
    async def test_get_runner_independent_of_extension_filter(self, plugins):
        """Selecting a Runner must not grant or require extension authorization."""
        ap = FakeApplication()
        registry = RunnerRegistry(ap)

        # Authorized - langbot plugin in bound list
        descriptor = await registry.get(
            TEST_CONTEXT,
            'plugin:langbot-team/LocalAgent/default',
            bound_plugins=['langbot-team/LocalAgent'],
        )
        assert descriptor is not None

        descriptor = await registry.get(
            TEST_CONTEXT,
            'plugin:alice/my-agent/custom',
            bound_plugins=plugins,
        )
        assert descriptor.id == 'plugin:alice/my-agent/custom'
        assert plugins in (None, [], ['langbot-team/LocalAgent'])


class TestRegistryMetadataForPipeline:
    """Tests for get_runner_metadata_for_pipeline."""

    @pytest.mark.asyncio
    async def test_get_metadata_options_and_stages(self):
        """Get metadata options and stages for pipeline UI."""
        ap = FakeApplication()
        registry = RunnerRegistry(ap)

        options, stages = await registry.get_runner_metadata_for_pipeline(TEST_CONTEXT)

        # Should have options for each runner
        assert len(options) == 2
        option_ids = [o['name'] for o in options]
        assert 'plugin:langbot-team/LocalAgent/default' in option_ids
        assert 'plugin:alice/my-agent/custom' in option_ids

        # Config comes from the typed manifest.
        assert len(stages) == 1
        assert stages[0]['name'] == 'plugin:alice/my-agent/custom'
        assert stages[0]['config'][0]['name'] == 'param1'
        assert stages[0]['config'][0]['type'] == 'string'
        assert stages[0]['config'][0]['id'] == 'plugin:alice/my-agent/custom.param1'

    @pytest.mark.asyncio
    async def test_personal_machine_requires_a_saved_processor_in_selector_metadata(self):
        from langbot.pkg.agent.runner.runtime_catalog import harness_catalog, runtime_descriptor

        registry = RunnerRegistry(FakeApplication())
        spec = harness_catalog()['codex']
        registry.list_runners = AsyncMock(
            return_value=[
                runtime_descriptor('personal', spec, requires_saved_binding=True),
                runtime_descriptor('shared', spec),
            ]
        )
        options, _ = await registry.get_runner_metadata_for_pipeline(TEST_CONTEXT)
        assert {o['name'] for o in options if o.get('requires_saved_binding')} == {'runtime:personal/codex'}

    @pytest.mark.asyncio
    async def test_metadata_refreshes_partial_startup_cache(self):
        """Pipeline metadata should not preserve an early partial discovery."""
        ap = FakeApplication()
        ap.plugin_connector.list_runners = AsyncMock(
            side_effect=ap.plugin_connector.list_runners,
        )
        registry = RunnerRegistry(ap)

        await registry.list_runners(TEST_CONTEXT)
        cache = registry._cache[('instance-test', 'workspace-test', 1)]
        cache.pop('plugin:alice/my-agent/custom')

        options, _ = await registry.get_runner_metadata_for_pipeline(TEST_CONTEXT)

        assert {item['name'] for item in options} == {
            'plugin:langbot-team/LocalAgent/default',
            'plugin:alice/my-agent/custom',
        }
        assert ap.plugin_connector.list_runners.await_count == 2


class TestDescriptorValidation:
    """Tests for descriptor validation."""

    def test_validate_runner_descriptor(self):
        """Validate correctly built descriptor."""
        descriptor = RunnerDescriptor(
            usages=['agent'],
            id='plugin:test/my-runner/default',
            source='plugin',
            label={'en_US': 'Test Runner'},
            plugin_author='test',
            plugin_name='my-runner',
            runner_name='default',
        )

        assert descriptor.id == 'plugin:test/my-runner/default'
        assert descriptor.get_plugin_id() == 'test/my-runner'
        assert 'protocol_version' not in RunnerDescriptor.model_fields

    def test_descriptor_capabilities(self):
        """Descriptor capability helper methods."""
        descriptor = RunnerDescriptor(
            usages=['agent'],
            id='plugin:test/my-runner/default',
            source='plugin',
            label={'en_US': 'Test Runner'},
            plugin_author='test',
            plugin_name='my-runner',
            runner_name='default',
            capabilities={'streaming': True, 'tool_calling': False},
        )

        assert descriptor.supports_streaming() is True
        assert descriptor.supports_tool_calling() is False
        assert descriptor.supports_knowledge_retrieval() is False


@pytest.mark.asyncio
async def test_registry_filters_usages_without_splitting_component_identity():
    ap = FakeApplication()
    entries = []
    for name, usages in [('agent', ['agent']), ('events', ['event']), ('both', ['agent', 'event'])]:
        entries.append(
            {
                'plugin_author': 'test',
                'plugin_name': 'runners',
                'runner_name': name,
                'manifest': {
                    'id': f'plugin:test/runners/{name}',
                    'name': name,
                    'component_kind': 'Runner',
                    'usages': usages,
                    'label': {'en_US': name},
                    'supported_event_patterns': ['group.member_joined'],
                },
            }
        )
    ap.plugin_connector.list_runners = AsyncMock(return_value=entries)
    registry = RunnerRegistry(ap)
    agents = await registry.list_runners(TEST_CONTEXT)
    processors = await registry.list_runners(TEST_CONTEXT, usage='event')
    assert [item.runner_name for item in agents] == ['agent', 'both']
    assert [item.runner_name for item in processors] == ['events', 'both']
    assert agents[-1].id == processors[-1].id
    assert (await registry.get(TEST_CONTEXT, processors[0].id)).usages == ['event']


@pytest.mark.asyncio
async def test_discovery_rejects_runner_without_usage_declaration():
    ap = FakeApplication()
    original = ap.plugin_connector.list_runners

    async def missing_usage(bound_plugins=None):
        runners = await original(bound_plugins)
        runners[0]['manifest'].pop('usages')
        return runners

    ap.plugin_connector.list_runners = missing_usage
    runners = await RunnerRegistry(ap).list_runners(TEST_CONTEXT, use_cache=False)
    assert [runner.id for runner in runners] == ['plugin:alice/my-agent/custom']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('plugin', 'harness'),
    [('CodexAgent', 'codex'), ('ClaudeCodeAgent', 'claude-code'), ('ACPAgentRunner', 'opencode')],
)
async def test_saved_plugin_binding_and_connected_program_do_not_replace_each_other(plugin, harness):
    from langbot.pkg.agent.runner.runtime_gateway import gateway_for

    ap = FakeApplication()
    connector = ap.plugin_connector
    connector.validate_workspace_context = AsyncMock(return_value=TEST_CONTEXT)
    plugin_id = f'plugin:langbot-team/{plugin}/default'
    runtime_id = f'runtime:desk/{harness}'
    entry = (await connector.list_runners())[0]
    entry['plugin_name'] = plugin
    entry['manifest'].update(id=plugin_id, label={'en_US': harness})
    connector.list_runners = AsyncMock(return_value=[entry])
    registry = RunnerRegistry(ap)
    saved = await registry.get(TEST_CONTEXT, plugin_id)
    gateway = gateway_for(ap)
    peer = await gateway.attach(
        TEST_CONTEXT,
        {'type': 'runtime.hello', 'version': 1, 'runtime_id': 'desk', 'harnesses': [harness]},
        send=AsyncMock(),
        validate=AsyncMock(return_value=True),
    )

    assert {r.id for r in await registry.list_runners(TEST_CONTEXT)} == {plugin_id, runtime_id}
    assert (await registry.get(TEST_CONTEXT, plugin_id)).source == saved.source == 'plugin'
    assert (await registry.get(TEST_CONTEXT, runtime_id)).source == 'runtime'

    connector.runtime_online = False
    with pytest.raises(RunnerNotFoundError):
        await registry.get(TEST_CONTEXT, plugin_id)
    assert (await registry.get(TEST_CONTEXT, runtime_id)).source == 'runtime'

    connector.runtime_online = True
    gateway.detach(peer)
    with pytest.raises(RunnerNotFoundError):
        await registry.get(TEST_CONTEXT, runtime_id)
    assert (await registry.get(TEST_CONTEXT, plugin_id)).id == saved.id == plugin_id
