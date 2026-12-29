"""Deterministic Runner for the Agent Team installation test. No LLM or network."""

import json
from langbot_plugin.api.definition.components.runner.runner import Runner
from langbot_plugin.api.entities.builtin.runner.result import RunnerResult
from langbot_plugin.api.entities.builtin.provider.message import Message


class ProbeRunner(Runner):
    async def run(self, ctx):
        instruction = ctx.event.data.get('instruction', '')
        if ctx.input.to_text() == 'GET_CONTEXT' or ctx.event.data.get('check_role'):
            prompt = await ctx.api.get_prompt()
            yield RunnerResult.run_completed(ctx.run_id, Message(role='assistant', content=json.dumps(prompt)))
            return
        answer = 'OPERATIONS_OK'
        if ctx.input.to_text() == 'Draft: welcome\n\nCheck a new draft':
            answer = 'DRAFT_FROM_SCHEDULE'
        elif ctx.input.to_text() == 'Edit: DRAFT_FROM_SCHEDULE':
            answer = 'APPROVED_FROM_SCHEDULE'
        elif ctx.input.to_text() == 'Draft: welcome':
            answer = 'FIRST_WELCOME'
        elif ctx.input.to_text() == 'Edit: FIRST_WELCOME':
            answer = 'EDITED_WELCOME'
        elif ctx.event.data.get('board_tool'):
            response = await ctx.api.call_tool(
                'agent_team_' + ctx.event.data['board_tool'], ctx.event.data.get('params', {})
            )
            answer = response if isinstance(response, str) else json.dumps(response)
        elif 'Task: Intro\nWrite a draft' in instruction:
            assert ('OPERATIONS_OK' in instruction) == instruction.startswith('Role: Editor\n')
        elif instruction == 'NATIVE_TEAM_REQUEST':
            prompt = str(await ctx.api.get_prompt())
            assert 'Editorial' in prompt and 'Coordinator' in prompt, prompt

            async def team_call(action, **args):
                raw = await ctx.api.call_tool('agent_team_' + action, args)
                result = json.loads(raw) if isinstance(raw, str) else raw
                assert result.get('ok'), result
                return result

            roster = (await team_call('list_teams'))['teams']
            assert len(roster) == 1 and roster[0]['description'] == 'Reports'
            for _ in range(2):
                task = await team_call(
                    'create_task', team=roster[0]['team'], title='Weekly feedback', brief='Report', request_id='weekly'
                )
                await team_call('dispatch_task', task=task['task'], target='team')
            answer = 'DISPATCHED ' + task['task']
        elif instruction.startswith('AgentTeam/'):
            stage = instruction.split('/')[1]
            data = json.loads(instruction.splitlines()[-1])
            assert ctx.input.to_text() == ''
            # FOLLOWUP uses "task" for a card ID. Only WORK carries an actual step.
            assert ctx.context.query_text == data['goal'] + ('\n' + data['task'] if stage == 'WORK' else '')
            rendered = ctx.get_turn_input()
            assert rendered.count(f'AgentTeam/{stage}/v1') == 1
            assert rendered.count('Context from huanghuoguoguo/AgentTeam') == 1
            prompt = await ctx.api.get_prompt()
            assert str(prompt).count('Context from huanghuoguoguo/AgentTeam') == 1
            if data.get('goal') == 'Weekly feedback':
                assert data['team_instructions'] == 'Use sources'
                assert 'agent_team_dispatch_task' not in [t.tool_name for t in ctx.resources.tools]
                if stage == 'PLAN':
                    answer = json.dumps({'steps': [{'member': 'm1', 'task': 'Summarize'}]})
                elif stage == 'WORK':
                    answer = 'FEEDBACK_SUMMARY'
                elif stage == 'REVIEW':
                    assert data['results'][0]['output'] == 'FEEDBACK_SUMMARY'
                    answer = json.dumps({'decision': 'ready', 'summary': 'CHECKED_FEEDBACK'})
            elif stage == 'PLAN':
                answer = json.dumps(
                    {
                        'steps': [
                            {'member': 'm1', 'task': 'Draft the announcement', 'after': []},
                            {'member': 'm2', 'task': 'Edit it', 'after': [1]},
                        ]
                    }
                )
            elif stage == 'WORK':
                if data['task'] == 'Edit it':
                    assert data['inputs'][0]['output'] == 'FIRST_DRAFT'
                    answer = 'REVISED' if data.get('feedback') == 'Refine title' else 'EDITED'
                else:
                    note = {'task': data['task_number'], 'text': 'Member finished', 'request_id': 'worker-update'}
                    yield RunnerResult.run_progress(ctx.run_id, stage='work', progress=30)
                    for _ in range(2):
                        reply = await ctx.api.call_tool('agent_team_comment_task', note)
                        assert 'queued' in str(reply), reply
                    answer = 'FIRST_DRAFT'
            elif stage == 'FOLLOWUP':
                assert len(data['comments']) == 1
                answer = 'LEADER_REPLIED' if data['comments'][0]['text'] == 'Member finished' else 'BOARD_REPLIED'
            elif stage == 'REVIEW':
                if data['checkpoint']:
                    answer = json.dumps({'decision': 'continue'})
                elif data['results'][1]['output'] == 'EDITED':
                    answer = json.dumps({'decision': 'revise', 'step': 2, 'summary': 'Refine title'})
                elif data['results'][1]['output'] == 'REVISED':
                    answer = json.dumps({'decision': 'ready', 'summary': 'APPROVAL_PENDING'})
        yield RunnerResult.run_completed(ctx.run_id, Message(role='assistant', content=answer))
