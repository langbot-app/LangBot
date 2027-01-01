"""Third-party Runner fixture. Only public SDK APIs and the standard library are available."""

import csv
from io import StringIO

from langbot_plugin.api.definition.components.runner import Runner, RunnerResult
from langbot_plugin.api.entities.builtin.provider.message import Message


class DefaultRunner(Runner):
    async def run(self, ctx):
        amounts = []
        async for file in ctx.files.inputs():
            rows = csv.DictReader(StringIO(file.content.decode('utf-8')))
            amounts.extend(int(row['amount']) for row in rows)

        summary = f'count,total\n{len(amounts)},{sum(amounts)}\n'
        try:
            await ctx.files.add('summary.csv', summary.encode(), mime_type='text/csv')
        except PermissionError:
            yield RunnerResult.run_failed(ctx.run_id, error='Output permission required')
            return
        if any(amount < 0 for amount in amounts):
            # Cancellation after selection must discard the provisional output.
            yield RunnerResult.run_cancelled(ctx.run_id, reason='Order cancelled', cleanup_confirmed=True)
            return

        if len(amounts) == 1:
            yield RunnerResult.run_completed(ctx.run_id)
            return
        yield RunnerResult.run_completed(ctx.run_id, message=Message(role='assistant', content='Summary ready'))
