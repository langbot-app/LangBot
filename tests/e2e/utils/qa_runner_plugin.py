"""Build the deterministic Runner, Tool, Command and EventListener plugin for real Runtime tests."""

from pathlib import Path
import textwrap


def write_qa_runner_plugin(plugin_root: Path) -> None:
    """Write a deterministic Runner plugin used by this E2E."""
    runner_dir = plugin_root / 'components' / 'runner'
    runner_dir.mkdir(parents=True, exist_ok=True)
    (plugin_root / 'README.md').write_text('# Runner QA\n\nDeterministic delivery checks.\n', encoding='utf-8')
    (plugin_root / 'assets').mkdir(parents=True, exist_ok=True)
    (plugin_root / 'assets' / 'icon.svg').write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"></svg>',
        encoding='utf-8',
    )
    (plugin_root / 'manifest.yaml').write_text(
        textwrap.dedent(
            """
            apiVersion: langbot/v1
            kind: Plugin
            metadata:
              author: e2e
              name: agent-runner-qa
              version: 0.1.0
              label:
                en_US: Runner QA
                zh_Hans: Runner QA
              description:
                en_US: Deterministic Runner E2E probe.
                zh_Hans: 确定性的 Runner E2E 探针。
              icon: assets/icon.svg
            spec:
              version: 0.1.0
              config: []
              components:
                Runner:
                  fromDirs:
                    - path: components/runner/
                Tool:
                  fromDirs:
                    - path: components/tools/
                Command:
                  fromDirs:
                    - path: components/commands/
                    - path: components/identity/
                EventListener:
                  fromDirs:
                    - path: components/event_listener/
              pages: []
            execution:
              python:
                path: main.py
                attr: RunnerQAPlugin
            """
        ).strip()
        + '\n',
        encoding='utf-8',
    )
    (plugin_root / 'main.py').write_text(
        textwrap.dedent(
            """
            from __future__ import annotations

            from langbot_plugin.api.definition.plugin import BasePlugin


            class RunnerQAPlugin(BasePlugin):
                async def initialize(self) -> None:
                    pass
            """
        ).strip()
        + '\n',
        encoding='utf-8',
    )
    (runner_dir / 'default.yaml').write_text(
        textwrap.dedent(
            """
            apiVersion: langbot/v1
            kind: Runner
            metadata:
              name: default
              label:
                en_US: QA Echo Runner
                zh_Hans: QA Echo Runner
              description:
                en_US: Echoes input and exercises run-scoped state APIs.
                zh_Hans: 回显输入并验证运行级状态 API。
            spec:
              usages: [agent]
              config:
                - name: prefix
                  type: string
                  label:
                    en_US: Echo prefix
                    zh_Hans: 回显前缀
                  default: 'e2e echo'
                  required: false
              capabilities:
                streaming: false
                tool_calling: true
              permissions:
                tools: [detail, call]
            execution:
              python:
                path: default.py
                attr: DefaultRunner
            """
        ).strip()
        + '\n',
        encoding='utf-8',
    )
    (runner_dir / 'default.py').write_text(
        textwrap.dedent(
            """
            from __future__ import annotations

            from typing import AsyncGenerator
            import json
            import logging
            from pathlib import Path

            from langbot_plugin.api.definition.components.runner.runner import Runner
            from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
            from langbot_plugin.api.entities.builtin.runner.result import RunnerResult
            from langbot_plugin.api.entities.builtin.provider.message import Message


            class DefaultRunner(Runner):
                async def run(self, ctx: RunnerContext) -> AsyncGenerator[RunnerResult, None]:
                    text = ctx.input.to_text()
                    if ctx.event.event_type == 'group.member_joined':
                        await ctx.call_tool('event_reply', {'text': 'Welcome to the group'})
                        yield RunnerResult.run_completed(ctx.run_id, finish_reason='stop')
                        return
                    if text == 'error-policy-probe':
                        yield RunnerResult.run_failed(ctx.run_id, 'QA runner failure at http://internal.invalid/api token=qa-private-value\\nTraceback (most recent call last): QA diagnostic')
                        return
                    if text == 'stream-policy-probe':
                        self.plugin.stream_rewrite_attempted = False
                        await ctx.call_tool('platform_send_message', {'target_type': 'group', 'target_id': 'qa-notifications', 'text': 'proactive text'})
                        async with ctx.reply_stream() as stream:
                            await stream.update('first')
                            await stream.update('first and last')
                        assert self.plugin.stream_rewrite_attempted
                        yield RunnerResult.run_completed(ctx.run_id, finish_reason='stop')
                        return
                    if text == 'hello from orchestrator e2e':
                        logging.getLogger(__name__).warning('Runner trace probe')
                    content = f'{ctx.config.get("prefix", "e2e echo")}: {text}'
                    self.plugin.runner_inputs = getattr(self.plugin, 'runner_inputs', []) + [text]
                    if text.startswith('media probe '):
                        import hashlib

                        (attachment,) = ctx.input.attachments
                        resolved = await ctx.read_input_attachment(attachment)
                        if resolved is None or resolved.ref != attachment.ref:
                            raise RuntimeError('Missing or mismatched input attachment')
                        content += f' sha256={hashlib.sha256(resolved.data).hexdigest()}'
                    if text.startswith('scope probe '):
                        content += f' [{ctx.conversation.session_id}]'
                    if text == 'lifecycle-counts':
                        content = json.dumps({'received': self.plugin.received, 'ran': self.plugin.runner_inputs})
                    if text.startswith('boundary probe'):
                        tools = await ctx.get_available_tools()
                        names = [item['name'] for item in tools]
                        tool_name = next((name for name in names if 'qa_boundary_tool' in name), 'qa_boundary_tool')
                        try:
                            result = await ctx.call_tool(tool_name, {})
                            denied = 'QA_TOOL_EXECUTED' not in json.dumps(result)
                        except Exception as exc:
                            result = str(exc)
                            denied = True
                        content = json.dumps({
                            'tool_result': str(result),
                            'tool_names': names,
                            'tool_denied': denied,
                            'listener_hits': getattr(self.plugin, 'boundary_listener_hits', 0),
                        })
                    yield RunnerResult.message_completed(
                        ctx.run_id,
                        Message(role='assistant', content=content),
                    )
                    yield RunnerResult.state_updated(
                        ctx.run_id,
                        'e2e.echo_count',
                        {'count': 1},
                        scope='conversation',
                    )
                    yield RunnerResult.run_completed(ctx.run_id, finish_reason='stop')
            """
        ).strip()
        + '\n',
        encoding='utf-8',
    )

    import yaml

    components = {
        'tools': (
            'Tool',
            'qa_boundary_tool',
            'BoundaryTool',
            {'parameters': {}, 'llm_prompt': 'QA boundary tool'},
            """
            from langbot_plugin.api.definition.components.tool.tool import Tool

            class BoundaryTool(Tool):
                async def call(self, params, session, query_id):
                    return {'result': 'QA_TOOL_EXECUTED'}
        """,
        ),
        'commands': (
            'Command',
            'qa_boundary_command',
            'BoundaryCommand',
            {},
            """
            from langbot_plugin.api.definition.components.command.command import Command
            from langbot_plugin.api.entities.builtin.command.context import CommandReturn
            from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

            class BoundaryCommand(Command):
                async def initialize(self):
                    await super().initialize()
                    @self.subcommand('')
                    async def handle(self, ctx):
                        yield CommandReturn(text='QA_COMMAND_EXECUTED')
                    @self.subcommand('query-probe')
                    async def probe(self, ctx):
                        await ctx.reply(MessageChain([Plain(text='command:' + await ctx.get_bot_uuid())]))
                        yield CommandReturn()
        """,
        ),
        'identity': (
            'Command',
            'whoami',
            'IdentityCommand',
            {'config': [{'name': 'identity', 'type': 'string', 'default': 'default', 'label': {'en_US': 'Identity'}}]},
            """
            from langbot_plugin.api.definition.components.command.command import Command
            from langbot_plugin.api.entities.builtin.command.context import CommandReturn

            class IdentityCommand(Command):
                async def initialize(self):
                    await super().initialize()
                    @self.subcommand('')
                    async def handle(self, ctx):
                        yield CommandReturn(text='plugin:' + ctx.config['identity'])
            """,
        ),
        'event_listener': (
            'EventListener',
            'boundary',
            'BoundaryListener',
            {},
            """
            from pathlib import Path
            from langbot_plugin.api.definition.components.common.event_listener import EventListener
            from langbot_plugin.api.entities import events
            from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

            class BoundaryListener(EventListener):
                async def initialize(self):
                    await super().initialize()
                    self.plugin.received = []
                    hook_calls = {}
                    async def trace_hook(ctx):
                        text = str(ctx.event.message_chain)
                        if not text.startswith('trace-hook:'):
                            return
                        calls = hook_calls.setdefault(text, [])
                        calls.append(ctx.event.event_name)
                        if text.endswith(':' + ctx.event.event_name):
                            await ctx.reply(MessageChain([Plain(text=' > '.join(calls))]))
                            ctx.prevent_default()
                    @self.handler(events.PersonMessageReceived)
                    async def person(ctx):
                        self.plugin.received.append(str(ctx.event.message_chain))
                        await trace_hook(ctx)
                    async def command(ctx):
                        if ctx.event.params == ['hook-probe', ctx.event.launcher_type]:
                            count = self.plugin.received.count(ctx.event.text_message)
                            ctx.event.reply_message_chain = MessageChain([Plain(text=f'{ctx.event.event_name}:{count}')])
                            ctx.prevent_default()
                    self.handler(events.PersonCommandSent)(command)
                    self.handler(events.GroupCommandSent)(command)
                    @self.handler(events.PersonNormalMessageReceived)
                    async def handle(ctx):
                        await trace_hook(ctx)
                        self.plugin.boundary_listener_hits = getattr(self.plugin, 'boundary_listener_hits', 0) + 1
                        if 'agent-probe intercept' in ctx.event.text_message:
                            ctx.event.reply_message_chain = MessageChain([Plain(text='handled before agent')])
                            ctx.prevent_default()
                        elif 'agent-probe replace-input' in ctx.event.text_message:
                            ctx.event.user_message_alter = 'updated input'
                    self.handler(events.GroupNormalMessageReceived)(trace_hook)
                    @self.handler(events.NormalMessageResponded)
                    async def responded(ctx):
                        if ctx.event.response_text == 'first and last':
                            ctx.event.reply_message_chain = MessageChain([Plain(text='replacement from observer')])
                            ctx.prevent_default()
                            self.plugin.stream_rewrite_attempted = True
                        if ctx.event.response_text == 'e2e echo: agent-probe replace-output':
                            ctx.event.reply_message_chain = MessageChain([Plain(text='updated output')])
                    @self.handler(events.GroupMessageReceived)
                    async def group(ctx):
                        self.plugin.received.append(str(ctx.event.message_chain))
                        await trace_hook(ctx)
                        if 'group-probe' in str(ctx.event.message_chain):
                            await ctx.reply(MessageChain([Plain(text='group:' + await ctx.get_bot_uuid())]))
                            ctx.prevent_default()
        """,
        ),
    }
    for directory, (kind, name, attr, spec, source) in components.items():
        target = plugin_root / 'components' / directory
        target.mkdir(parents=True, exist_ok=True)
        (target / f'{name}.yaml').write_text(
            yaml.safe_dump(
                {
                    'apiVersion': 'v1',
                    'kind': kind,
                    'metadata': {'name': name, 'label': {'en_US': name}, 'description': {'en_US': name}},
                    'spec': spec,
                    'execution': {'python': {'path': f'{name}.py', 'attr': attr}},
                }
            ),
            encoding='utf-8',
        )
        (target / f'{name}.py').write_text(textwrap.dedent(source), encoding='utf-8')

    processor_dir = runner_dir
    (processor_dir / 'welcome.yaml').write_text(
        textwrap.dedent("""
        apiVersion: langbot/v1
        kind: Runner
        metadata:
          name: welcome
          label: {en_US: Welcome processor, zh_Hans: Welcome processor}
        spec:
          usages: [event]
          events: [group.member_joined, message.received]
          config:
            - name: greeting
              type: string
              required: true
              label: {en_US: Greeting, zh_Hans: Greeting}
              default: Hello
          capabilities: {tool_calling: true}
          permissions:
            tools: [detail, call]
        execution:
          python: {path: welcome.py, attr: WelcomeProcessor}
    """)
    )
    (processor_dir / 'welcome.py').write_text(
        textwrap.dedent("""
        from langbot_plugin.api.definition.components.runner import Runner, RunnerContext
        from langbot_plugin.api.entities.builtin.platform.events import MemberJoinedEvent, MessageReceivedEvent

        class WelcomeProcessor(Runner):
            async def initialize(self):
                @self.handler(MessageReceivedEvent)
                async def message(ctx: RunnerContext):
                    await self.plugin.call_tool('event_reply', {'text': ctx.config['greeting']})

                @self.handler(MemberJoinedEvent)
                async def handle(ctx: RunnerContext):
                    await ctx.log('Handling ' + str(ctx.platform_event.member.id))
                    tools = await ctx.get_available_tools()
                    assert any(tool['name'] == 'event_reply' for tool in tools)
                    result = await self.plugin.call_tool('event_reply', {'text': ctx.config['greeting'] + ', ' + (ctx.platform_event.member.nickname or str(ctx.platform_event.member.id))})
                    await ctx.log('Reply simulated: ' + str(result.get('mock')))
    """)
    )
