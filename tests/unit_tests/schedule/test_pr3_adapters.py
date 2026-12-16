from types import SimpleNamespace

import pytest

from langbot.pkg.agent.schedule_executor import AgentScheduledExecutor
from langbot.pkg.platform.schedule_executor import BotMessageScheduledExecutor
from langbot.pkg.schedule.schemas import validate_action_spec
from langbot.pkg.schedule.spi import ErrorBucket, ScheduledExecutionContext


def context(action_type, action_spec):
    return ScheduledExecutionContext(
        workspace_uuid='workspace',
        task_uuid='task',
        run_uuid='run',
        occurrence_key='occurrence',
        trigger_source='schedule',
        scheduled_for=None,
        action_type=action_type,
        action_spec=action_spec,
    )


def bot_action():
    return {
        'type': 'bot_message',
        'bot_uuid': 'bot',
        'target': {'target_type': 'group', 'target_id': 'group'},
        'message_chain': [{'type': 'text', 'text': 'hello'}],
    }


def agent_action(**extra):
    return {'type': 'agent', 'agent_uuid': 'agent', 'prompt_template': 'hello', **extra}


def test_action_spec_union_validates_and_rejects_unknown_type():
    assert validate_action_spec(bot_action()).type == 'bot_message'
    with pytest.raises(ValueError):
        validate_action_spec({'type': 'unknown'})


@pytest.mark.asyncio
async def test_bot_executor_delivers_and_records_result():
    calls = []

    class Delivery:
        async def deliver(self, *args, **kwargs):
            calls.append((args, kwargs))
            return 'message'

    result = await BotMessageScheduledExecutor(delivery_service=Delivery()).execute(
        context('bot_message', bot_action())
    )
    assert result.status == 'completed'
    assert result.monitoring_message_id == 'message'
    assert calls


@pytest.mark.asyncio
async def test_bot_executor_maps_disabled_bot():
    from langbot.pkg.platform.schedule_delivery import ScheduleDeliveryError

    class Delivery:
        async def deliver(self, *args, **kwargs):
            raise ScheduleDeliveryError(ErrorBucket.SKIPPED, 'bot_disabled')

    result = await BotMessageScheduledExecutor(delivery_service=Delivery()).execute(
        context('bot_message', bot_action())
    )
    assert result.status == 'skipped'
    assert result.error_bucket == ErrorBucket.SKIPPED


@pytest.mark.asyncio
async def test_agent_executor_filters_empty_and_no_reply():
    class Delivery:
        async def deliver(self, *args, **kwargs):
            raise AssertionError('empty results must not be delivered')

    agent_service = SimpleNamespace(get_agent=lambda *args: {'uuid': 'agent', 'config': {'runner_id': 'runner'}})
    executor = AgentScheduledExecutor(
        agent_service=agent_service,
        runner=lambda *args: '[NO_REPLY]',
        delivery_service=Delivery(),
    )
    result = await executor.execute(
        context(
            'agent',
            agent_action(
                response_delivery={
                    'mode': 'bot_target',
                    'condition': 'on_non_empty',
                    'bot_uuid': 'bot',
                    'target': {'target_type': 'group', 'target_id': 'group'},
                }
            ),
        )
    )
    assert result.status == 'completed'


@pytest.mark.asyncio
async def test_agent_executor_reports_missing_agent():
    executor = AgentScheduledExecutor(agent_service=SimpleNamespace(get_agent=lambda *args: None))
    result = await executor.execute(context('agent', agent_action()))
    assert result.error_bucket == ErrorBucket.PERMANENT_INVALID


@pytest.mark.asyncio
async def test_agent_executor_not_found_can_deliver_failure_notice():
    calls = []

    class Delivery:
        async def deliver(self, *args, **kwargs):
            calls.append((args, kwargs))

    executor = AgentScheduledExecutor(
        agent_service=SimpleNamespace(get_agent=lambda *args: None),
        delivery_service=Delivery(),
    )
    result = await executor.execute(
        context(
            'agent',
            agent_action(
                response_delivery={
                    'mode': 'bot_target',
                    'condition': 'on_failure',
                    'bot_uuid': 'bot',
                    'target': {'target_type': 'group', 'target_id': 'group'},
                }
            ),
        )
    )

    assert result.error_bucket == ErrorBucket.PERMANENT_INVALID
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_agent_executor_delivers_on_failure_without_masking_error():
    calls = []

    class Delivery:
        async def deliver(self, *args, **kwargs):
            calls.append((args, kwargs))
            return 'failure-message'

    agent_service = SimpleNamespace(get_agent=lambda *args: {'uuid': 'agent', 'config': {'runner_id': 'runner'}})

    def fail(*args):
        raise RuntimeError('secret provider detail')

    executor = AgentScheduledExecutor(
        agent_service=agent_service,
        runner=fail,
        delivery_service=Delivery(),
    )
    result = await executor.execute(
        context(
            'agent',
            agent_action(
                response_delivery={
                    'mode': 'bot_target',
                    'condition': 'on_failure',
                    'bot_uuid': 'bot',
                    'target': {'target_type': 'group', 'target_id': 'group'},
                }
            ),
        )
    )

    assert result.error_bucket == ErrorBucket.TEMPORARY_UNAVAILABLE
    assert result.status == 'failed'
    assert len(calls) == 1
    assert calls[0][0][4] == {'type': 'text', 'text': 'Scheduled agent execution failed.'}


def test_sandbox_group_requires_an_isolated_member_action_and_valid_label():
    workflow = {'type': 'workflow', 'workflow_uuid': 'workflow', 'input_text': 'summary'}
    for action in (agent_action(), workflow):
        assert validate_action_spec(dict(action, sandbox_group='x' * 128)).sandbox_group == 'x' * 128
        for label in ('', ' ', 'a/b', 'x' * 129, 'a\nb', 1, False, {'id': 'a'}):
            with pytest.raises(ValueError):
                validate_action_spec(dict(action, sandbox_group=label))
        with pytest.raises(ValueError):
            validate_action_spec(dict(action, sandbox_scope='plugin', sandbox_group='member'))
    delivery = {'mode': 'bot_target', 'bot_uuid': 'bot', 'target': {'target_type': 'person', 'target_id': 'user'}}
    for action in (
        agent_action(conversation_mode='target_session'),
        agent_action(response_delivery=delivery),
        dict(workflow, input_text=None),
        dict(workflow, input_text=' '),
        dict(workflow, start_step_id='step'),
        dict(workflow, targets=[{'target_id': 'user'}]),
        dict(workflow, bot_uuid='bot'),
        bot_action(),
    ):
        with pytest.raises(ValueError):
            validate_action_spec(dict(action, sandbox_group='member'))
