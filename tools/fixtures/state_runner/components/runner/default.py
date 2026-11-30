import json

from langbot_plugin.api.definition.components.runner.runner import Runner
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.runner import RunnerResult


class StateRunner(Runner):
    async def run(self, ctx):
        command = json.loads(ctx.input.to_text())
        key = 'probe.value'
        observed = {
            'value': (await ctx.state_get('runner', key))['value'],
            'keys': (await ctx.state_list('runner', prefix='probe.'))['keys'],
            'snapshot': ctx.state.runner.get(key),
        }
        if command['op'] == 'set':
            observed.update(await ctx.state_set('runner', key, command['value']))
        elif command['op'] == 'delete':
            observed.update(await ctx.state_delete('runner', key))
        observed['run_id'] = ctx.run_id
        yield RunnerResult.message_completed(ctx.run_id, Message(role='assistant', content=json.dumps(observed)))
        yield RunnerResult.run_completed(ctx.run_id)
