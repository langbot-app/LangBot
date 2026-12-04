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
        elif command['op'] == 'set_other':
            observed['other'] = await ctx.state_set('runner', 'other.value', command['value'])
        elif command['op'] == 'set_extra':
            observed['extra'] = await ctx.state_set('runner', 'probe.extra', command['value'])
        elif command['op'] == 'read_missing':
            observed['missing'] = await ctx.state_get('runner', 'probe.missing')
        elif command['op'] == 'delete_missing':
            observed['missing'] = await ctx.state_delete('runner', 'probe.missing')
        elif command['op'] == 'list_limit':
            observed['listed'] = await ctx.state_list('runner', prefix='probe.', limit=command['limit'])
        elif command['op'] == 'bulk_fill':
            for index in range(command['count']):
                await ctx.state_set('runner', f'bulk.{index:03d}', index)
            observed['filled'] = command['count']
        elif command['op'] == 'list_bulk':
            observed['listed'] = await ctx.state_list('runner', prefix='bulk.', limit=100)
        elif command['op'] == 'cleanup':
            deleted = 0
            while True:
                listing = await ctx.state_list('runner', limit=100)
                keys = listing['keys']
                for state_key in keys:
                    if (await ctx.state_delete('runner', state_key))['success']:
                        deleted += 1
                if not keys or not listing['has_more']:
                    break
            remaining = await ctx.state_list('runner', limit=100)
            observed['cleanup'] = {'deleted': deleted, 'remaining': remaining}
        elif command['op'] == 'conversation':
            observed['conversation'] = {
                'seeded': ctx.state.conversation.get('external.conversation_id'),
                'expected': ctx.conversation.conversation_id if ctx.conversation else None,
            }
        observed['run_id'] = ctx.run_id
        yield RunnerResult.message_completed(ctx.run_id, Message(role='assistant', content=json.dumps(observed)))
        yield RunnerResult.run_completed(ctx.run_id)
