"""Tests for dynamic default pipeline config rendering."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.api.http.service.model import LLMModelsService


class FakeLogger:
    def warning(self, msg):
        pass


class FakeRegistry:
    def __init__(self, runners):
        self.runners = runners

    async def list_runners(self, context, bound_plugins=None):
        return self.runners

    async def get(self, context, runner_id):
        return next(runner for runner in self.runners if runner.id == runner_id)


def make_runner(runner_id: str, config_schema: list[dict]):
    parts = runner_id.removeprefix('plugin:').split('/')
    return RunnerDescriptor(
        usages=['agent'],
        id=runner_id,
        source='plugin',
        label={'en_US': runner_id},
        plugin_author=parts[0],
        plugin_name=parts[1],
        runner_name=parts[2],
        config_schema=config_schema,
    )


@pytest.mark.asyncio
async def test_default_pipeline_config_uses_first_installed_runner_schema():
    local_agent = make_runner(
        'plugin:langbot-team/LocalAgent/default',
        [
            {'name': 'model', 'type': 'model-fallback-selector', 'default': {'primary': '', 'fallbacks': []}},
            {'name': 'prompt', 'type': 'prompt-editor', 'default': [{'role': 'system', 'content': 'Hello'}]},
        ],
    )
    custom_agent = make_runner(
        'plugin:alice/custom-agent/default',
        [{'name': 'api-key', 'type': 'string', 'default': ''}],
    )
    ap = SimpleNamespace(
        logger=FakeLogger(),
        runner_registry=FakeRegistry([custom_agent, local_agent]),
    )
    ap.llm_model_service = LLMModelsService(ap)

    config = await PipelineService(ap).get_default_pipeline_config('workspace-test')

    assert config['ai']['runner']['id'] == 'plugin:alice/custom-agent/default'
    assert config['ai']['runner_config'] == {
        'plugin:alice/custom-agent/default': {
            'api-key': '',
        },
    }


@pytest.mark.asyncio
async def test_default_pipeline_config_uses_requested_runner_schema():
    first = make_runner(
        'plugin:alice/custom-agent/default',
        [{'name': 'api-key', 'type': 'string', 'default': ''}],
    )
    selected = make_runner(
        'plugin:langbot-team/LocalAgent/default',
        [{'name': 'temperature', 'type': 'number', 'default': 0.2}],
    )
    ap = SimpleNamespace(
        logger=FakeLogger(),
        runner_registry=FakeRegistry([first, selected]),
    )
    ap.llm_model_service = LLMModelsService(ap)

    config = await PipelineService(ap).get_default_pipeline_config('workspace-test', selected.id)

    assert config['ai']['runner']['id'] == selected.id
    assert config['ai']['runner_config'] == {selected.id: {'temperature': 0.2}}


@pytest.mark.asyncio
async def test_default_pipeline_config_stays_neutral_without_installed_runners():
    ap = SimpleNamespace(
        logger=FakeLogger(),
        runner_registry=FakeRegistry([]),
    )

    config = await PipelineService(ap).get_default_pipeline_config('workspace-test')

    assert config['ai']['runner']['id'] == ''
    assert config['ai']['runner_config'] == {}


@pytest.mark.asyncio
async def test_default_pipeline_config_hides_thinking_by_default():
    """LANG-877: new Chats strip model thinking, and the Runner copy agrees."""
    local_agent = make_runner(
        'plugin:langbot-team/LocalAgent/default',
        [
            {'name': 'timeout', 'type': 'integer', 'default': 300},
            {'name': 'remove-think', 'type': 'boolean', 'default': False},
        ],
    )
    ap = SimpleNamespace(
        logger=FakeLogger(),
        runner_registry=FakeRegistry([local_agent]),
    )
    ap.llm_model_service = LLMModelsService(ap)

    config = await PipelineService(ap).get_default_pipeline_config('workspace-test')

    assert 'remove-think' not in config['output']['misc']
    assert config['ai']['runner_config'][local_agent.id] == {'timeout': 300, 'remove-think': True}


@pytest.mark.asyncio
async def test_new_chat_runner_defaults_hide_thinking_for_any_runner():
    schema = [
        {'name': 'api-key', 'type': 'string', 'default': ''},
        {'name': 'remove-think', 'type': 'boolean', 'default': False},
    ]
    runner = make_runner('plugin:alice/custom-agent/default', schema)
    assert PipelineService.new_chat_runner_defaults(runner) == {'api-key': '', 'remove-think': True}
    runner.config_schema = schema[:1]
    assert PipelineService.new_chat_runner_defaults(runner) == {'api-key': ''}


async def _configure_local_agent(ap, ai):
    service = PipelineService(ap)
    service.get_pipeline = AsyncMock(return_value={'config': {'ai': ai}, 'extensions_preferences': {}})
    service.update_pipeline = AsyncMock()
    ap.model_mgr = SimpleNamespace(get_model_by_uuid=AsyncMock())
    await service.configure_local_agent('workspace-test', 'p1', 'm1', 'Help.', [])
    return service.update_pipeline.await_args.args[2]['config']['ai']['runner_config']


@pytest.fixture
def knowledge_runner():
    local = make_runner(
        'plugin:langbot-team/LocalAgent/default',
        [
            {'name': 'model', 'type': 'model-fallback-selector'},
            {'name': 'knowledge-bases', 'type': 'knowledge-base-multi-selector'},
        ],
    )
    local.capabilities.tool_calling = local.capabilities.knowledge_retrieval = True
    local.permissions.tools = ['call']
    local.permissions.knowledge_bases = ['retrieve']
    return local


@pytest.mark.asyncio
async def test_new_chat_defaults_to_automatic_retrieval_when_supported(knowledge_runner):
    local = knowledge_runner
    ap = SimpleNamespace(logger=FakeLogger(), runner_registry=FakeRegistry([local]))
    ap.llm_model_service = LLMModelsService(ap)
    ap.llm_model_service.get_default_model = AsyncMock(return_value='primary')

    config = await PipelineService(ap).get_default_pipeline_config('workspace-test', local.id)
    selected = config['ai']['runner_config'][local.id]
    assert selected['knowledge-retrieval-mode'] == 'automatic'
    assert selected['model']['primary'] == 'primary'

    local.permissions.tools = []
    config = await PipelineService(ap).get_default_pipeline_config('workspace-test')
    assert 'knowledge-retrieval-mode' not in config['ai']['runner_config'][local.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('saved', 'expected'),
    [(None, 'automatic'), ({}, None), ({'knowledge-retrieval-mode': 'agentic'}, 'agentic')],
)
async def test_configure_local_agent_only_defaults_new_runner_configs(knowledge_runner, saved, expected):
    ap = SimpleNamespace(logger=FakeLogger(), runner_registry=FakeRegistry([knowledge_runner]))
    runner_id = knowledge_runner.id
    ai = {'runner': {'id': ''}, 'runner_config': {}}
    if saved is not None:
        ai = {'runner': {'id': runner_id}, 'runner_config': {runner_id: saved}}
    configs = await _configure_local_agent(ap, ai)
    assert configs[runner_id].get('knowledge-retrieval-mode') == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', [None, 'agentic'])
async def test_import_and_copy_preserve_retrieval_mode(knowledge_runner, mode):
    runner_id = knowledge_runner.id
    params = {'knowledge-retrieval-mode': mode} if mode else {}
    config = {'ai': {'runner': {'id': runner_id}, 'runner_config': {runner_id: params}}}
    original = SimpleNamespace(name='Guide', description='', config=config, stages=[], extensions_preferences={})
    execute = AsyncMock(return_value=SimpleNamespace(first=lambda: original))
    ap = SimpleNamespace(
        runner_registry=FakeRegistry([knowledge_runner]),
        instance_config=SimpleNamespace(data={}),
        application_api=SimpleNamespace(_operations={}),
        persistence_mgr=SimpleNamespace(execute_async=execute),
        pipeline_mgr=SimpleNamespace(load_pipeline=AsyncMock()),
        ver_mgr=SimpleNamespace(get_current_version=lambda: 'test'),
    )
    service = PipelineService(ap)
    service.get_pipeline = AsyncMock(return_value={})
    await service.create_pipeline('workspace-test', {'name': 'Guide', 'config': config})
    await service.copy_pipeline('workspace-test', 'guide')
    inserts = [args.args[0].compile().params for args in execute.await_args_list if args.args[0].is_insert]
    assert len(inserts) == 2
    for row in inserts:
        assert row['config']['ai']['runner_config'][runner_id].get('knowledge-retrieval-mode') == mode


@pytest.mark.asyncio
async def test_configure_local_agent_on_runnerless_chat_starts_from_new_chat_defaults():
    """LANG-898: a Chat created before LocalAgent was installed, then configured
    through pipeline.configure_local_agent, must still hide thinking."""
    local_agent = make_runner(
        'plugin:langbot-team/LocalAgent/default',
        [
            {'name': 'timeout', 'type': 'integer', 'default': 300},
            {'name': 'remove-think', 'type': 'boolean', 'default': False},
        ],
    )
    ap = SimpleNamespace(logger=FakeLogger(), runner_registry=FakeRegistry([local_agent]))

    configs = await _configure_local_agent(ap, {'runner': {'id': '', 'expire-time': 0}, 'runner_config': {}})
    local = configs[local_agent.id]
    assert local['timeout'] == 300 and local['remove-think'] is True
    assert local['model']['primary'] == 'm1'

    # Registry unavailable: still hide thinking.
    ap = SimpleNamespace(logger=FakeLogger(), runner_registry=None)
    configs = await _configure_local_agent(ap, {'runner': {'id': ''}, 'runner_config': {}})
    assert configs[local_agent.id]['remove-think'] is True


@pytest.mark.asyncio
async def test_configure_local_agent_keeps_existing_remove_think_choice():
    runner_id = 'plugin:langbot-team/LocalAgent/default'
    ap = SimpleNamespace(logger=FakeLogger(), runner_registry=FakeRegistry([]))
    configs = await _configure_local_agent(
        ap, {'runner': {'id': runner_id}, 'runner_config': {runner_id: {'remove-think': False}}}
    )
    assert configs[runner_id]['remove-think'] is False


@pytest.mark.asyncio
async def test_configure_local_agent_keeps_group_context():
    runner_id = 'plugin:langbot-team/LocalAgent/default'
    ap = SimpleNamespace(logger=FakeLogger(), runner_registry=FakeRegistry([]), model_mgr=None)
    service = PipelineService(ap)
    ai = {'runner': {'id': runner_id, 'group-context': 'group'}, 'runner_config': {runner_id: {}}}
    service.get_pipeline = AsyncMock(return_value={'config': {'ai': ai}, 'extensions_preferences': {}})
    service.update_pipeline = AsyncMock()
    ap.model_mgr = SimpleNamespace(get_model_by_uuid=AsyncMock())
    await service.configure_local_agent('workspace-test', 'p1', 'm1', 'Help.', [])
    runner = service.update_pipeline.await_args.args[2]['config']['ai']['runner']
    assert runner == {'id': runner_id, 'group-context': 'group', 'expire-time': 0}
