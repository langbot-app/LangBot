import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.workflow import activity
from langbot.pkg.workflow.flow import execute_flow
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.unit_tests.workflow.test_flow import node, path


@pytest.fixture
def setup(monkeypatch):
    language = AsyncMock(return_value='zh_Hans')
    monkeypatch.setattr(activity, 'get_workspace_language', language)
    runtime = WorkflowRuntime(SimpleNamespace(workspace_uuid='workspace'), test=True)
    return runtime, language


@pytest.mark.parametrize(
    'settings', [{}, {'activity-enabled': False}, {'activity-enabled': True, 'activity-tool': False}]
)
async def test_disabled_never_looks_up_language(setup, settings):
    runtime, language = setup
    runtime.activity_config = settings
    await activity.notify_activity(None, runtime, 'tool', 'get_group_info')
    assert not runtime.replies
    language.assert_not_awaited()


async def test_notice_has_workspace_language_source_and_literal_override(setup):
    runtime, language = setup
    runtime.activity_config = {'activity-enabled': True, 'activity-show-source': True}
    await activity.notify_activity(None, runtime, 'tool', 'get_group_info', source='platform')
    assert str(runtime.replies[0]) == '🛠️ Agent 正在调用工具：get_group_info · 平台'
    language.assert_awaited_once_with(None, 'workspace')
    runtime.activity_config['knowledge-retrieval-hint'] = 'Searching {name} {untouched}'
    await activity.notify_activity(None, runtime, 'knowledge', 'Docs')
    assert str(runtime.replies[1]) == 'Searching Docs {untouched}'


async def test_delivery_errors_are_optional_but_cancellation_propagates(setup):
    runtime, _ = setup
    runtime.activity_config = {'activity-enabled': True}
    runtime.notice_sender = AsyncMock(side_effect=OSError('offline'))
    await activity.notify_activity(None, runtime, 'tool', 'get_group_info')
    assert not runtime.replies
    runtime.notice_sender.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await activity.notify_activity(None, runtime, 'tool', 'get_group_info')


async def test_notice_timeout_does_not_stop_workflow(setup, monkeypatch):
    runtime, _ = setup
    runtime.activity_config = {'activity-enabled': True}
    timeout = asyncio.timeout
    monkeypatch.setattr(activity.asyncio, 'timeout', lambda _: timeout(0.01))

    # An async sender must be awaited through its entire operation.
    async def blocked(_):
        await asyncio.sleep(60)

    runtime.notice_sender = AsyncMock(side_effect=blocked)
    await activity.notify_activity(None, runtime, 'tool', 'get_group_info')
    assert not runtime.replies


async def test_flow_notices_precede_knowledge_and_platform_then_final_reply(setup):
    runtime, _ = setup
    delivered = []
    runtime.activity_config = {'activity-enabled': True, 'activity-show-source': True}

    async def notice(chain):
        delivered.append(str(chain))

    runtime.notice_sender = notice

    async def retrieve(*args):
        assert '正在查询知识库：Docs' in delivered[-1]
        return [SimpleNamespace(id='chunk', content=[SimpleNamespace(type='text', text='answer')])]

    async def group_info(**kwargs):
        assert 'get_group_info · 平台' in delivered[-1]
        return {'name': 'Group'}

    kb = SimpleNamespace(name='Docs', retrieve=retrieve)
    adapter = SimpleNamespace(get_supported_apis=lambda: ['get_group_info'], get_group_info=group_info)
    app = SimpleNamespace(
        rag_mgr=SimpleNamespace(get_knowledge_base_by_uuid=AsyncMock(return_value=kb)),
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter))),
    )
    runtime.execution_context.bot_uuid = 'bot'
    graph = path(
        node('start'),
        node('knowledge', kb_uuid='kb', query='question'),
        node('platform', action='get_group_info', params={'group_id': '1'}),
        node('reply', text='{{knowledge.text}}'),
    )
    steps, error = await execute_flow(
        graph, {}, ap=app, runtime=runtime, memory={}, save_memory=None, history=[], models=None, targets=None
    )
    assert error is None
    assert len(delivered) == 2
    assert [str(chain) for chain in runtime.replies] == ['answer']
    assert [step['status'] for step in steps] == ['completed'] * 4


@pytest.mark.parametrize('value', [None, [], True, {'activity-enabled': 'true'}, {'activity-tool': 1}])
def test_invalid_activity_settings_block_execution(value):
    graph = {**path(node('start')), 'activity': value}
    assert {'code': 'invalid_graph', 'severity': 'error', 'field': 'activity'} in validate(graph)
