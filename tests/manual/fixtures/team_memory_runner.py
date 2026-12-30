"""Offline, deterministic actor. No access to another turn or to the expected secret."""

import asyncio
import hashlib
import json
import re
import secrets

from langbot_plugin.api.definition.components.runner.runner import Runner
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.runner.result import RunnerResult


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class ProbeRunner(Runner):
    async def run(self, ctx):
        task = ctx.get_scheduled_task()
        mode = task.instruction.split('Task: ')[1].split()[0]
        write_tool = ctx.config['write_tool']
        read_tool = ctx.config['read_tool']
        pc = read_tool == 'powercontext_recall'
        tools = {t.tool_name for t in ctx.resources.tools if 'call' in t.operations}
        rendered = ctx.get_turn_input()
        result = dict(
            run=ctx.run_id,
            workspace=ctx.conversation.workspace_id,
            conversation=ctx.conversation.conversation_id,
            mode=mode,
            tools=sorted(tools),
            auto='CHECKPOINT-' in rendered,
            copies=rendered.count('CHECKPOINT-'),
            recalled=[digest(item) for item in re.findall(r'CHECKPOINT-[a-f0-9]{32}', rendered)],
            profile='Speaker Profile' in rendered or 'Session Memory' in rendered,
        )
        try:
            if mode == 'handoff':
                assert tools == {'exec'}, tools
                key = (await ctx.api.get_box_status()).required_reuse_key
                box = await ctx.api.acquire_box(key)
                await ctx.bind_box(box.id)
                result['box'] = box.id
                if ctx.input.attachments:
                    (attachment,) = ctx.input.attachments
                    assert attachment.name == 'handoff.txt'
                    raw = await ctx.read_input_attachment(attachment)
                    result['digest'] = digest(raw.data.decode())
                    check = await ctx.call_tool('exec', {'command': 'test ! -e /workspace/private-marker'})
                    assert check['exit_code'] == 0, check
                else:
                    check = await ctx.call_tool('exec', {'command': 'touch /workspace/private-marker'})
                    assert check['exit_code'] == 0, check
                    value = secrets.token_hex(20)
                    result['digest'] = digest(value)
                    output = await ctx.register_run_output(
                        'handoff.txt', value.encode(), mime_type='text/plain', upload_id='selected'
                    )
                    await ctx.register_run_output('draft.txt', b'draft', mime_type='text/plain', upload_id='draft')
                    await ctx.commit_run_files([output.id])
            elif mode == 'hold':
                # The permission probe Page releases both occupied Workspace slots.
                if not hasattr(self.plugin, 'gate'):
                    self.plugin.gate = asyncio.Event()
                    self.plugin.started = 0
                self.plugin.started += 1
                await asyncio.wait_for(self.plugin.gate.wait(), timeout=60)
            elif mode in ('write', 'read', 'files'):
                status = await ctx.api.get_box_status()
                assert status.available and status.required_reuse_key, status
                box = await ctx.api.acquire_box(status.required_reuse_key)
                await ctx.bind_box(box.id)
                result['box'] = box.id
                file = '/workspace/team-test-proof'
                nonce = secrets.token_hex(16)
                cmd = (
                    f'echo {nonce} > {file} && cat {file}'
                    if mode == 'write'
                    else f'if test -e {file}; then cat {file}; else echo ABSENT; fi'
                )
                if mode == 'files':
                    cmd = f'if ! test -e {file}; then echo {nonce} > {file}; fi && cat {file}'
                check = await ctx.api.call_tool('exec', {'command': cmd})
                if isinstance(check, str):
                    check = json.loads(check)
                assert check['exit_code'] == 0, check
                content = check['stdout'].strip()
                assert content
                if mode == 'write':
                    assert content == nonce
                result['file'] = 'ABSENT' if content == 'ABSENT' else digest(content)
            if mode == 'write':
                marker = 'CHECKPOINT-' + secrets.token_hex(16)
                if pc:
                    reply = await ctx.api.call_tool(write_tool, {'text': marker, 'reason': 'run:' + ctx.run_id})
                    assert 'Artifacts: ' in reply, reply
                    refs, _ = json.JSONDecoder().raw_decode(reply.split('Artifacts: ', 1)[1])
                    result['artifact'] = refs[0]
                    result['source_accepted'] = ' Source accepted: ' in reply
                    result['source_id'] = reply.split(' Source accepted: ')[-1].rstrip('.')
                else:
                    reply = await ctx.api.call_tool(write_tool, {'content': marker, 'source_ref': ctx.run_id})
                    assert marker in str(reply), reply
                result['written'] = digest(marker)
            elif mode == 'denied':
                assert read_tool not in tools
                try:
                    await ctx.api.call_tool(read_tool, {'query': 'checkpoint'})
                except Exception as exc:
                    result['denial'] = type(exc).__name__
            elif mode not in ('files', 'hold', 'handoff'):
                reply = await ctx.api.call_tool(read_tool, {'query': 'checkpoint'})
                if reply in ('No relevant memories found.', 'No relevant PowerContext memories found.'):
                    result['hits'] = []
                elif pc:
                    data = json.loads(reply) if isinstance(reply, str) else reply
                    result['hits'] = [
                        {'hash': digest(hit['memory']['text']), 'artifact': hit['memory']['artifact']}
                        for hit in data['hits']
                    ]
                else:
                    data = json.loads(reply) if isinstance(reply, str) else reply
                    assert set(data) == {'episodes'}, str(data.keys())
                    result['hits'] = [
                        {
                            'hash': digest(r['content']),
                            'source': r['source_ref'],
                            'sender': r['sender_id'],
                            'episode': r['id'],
                        }
                        for r in data['episodes']
                    ]
        except Exception as error:
            result['error'] = type(error).__name__ + ' ' + str(error)[:400]
        yield RunnerResult.run_completed(ctx.run_id, Message(role='assistant', content=json.dumps(result)))
