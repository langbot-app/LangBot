"""Host runtime bound to a single workflow execution.

Workflow protocol models are plain data. Live objects such as the Workspace
execution context and the platform adapter that received the event are
passed to the tree executor so nodes can reach them without
serializing them into the execution record.
"""

from __future__ import annotations

import dataclasses
import typing

import langbot_plugin.api.entities.builtin.platform.message as platform_message

from ..entity.shared_sandbox import SharedSandbox

if typing.TYPE_CHECKING:
    from ..api.http.context import ExecutionContext as WorkspaceExecutionContext
    from ..api.context import RequestContext

ReplySender = typing.Callable[[platform_message.MessageChain, bool], typing.Awaitable[str | None]]
TargetSender = typing.Callable[[str, str, platform_message.MessageChain], typing.Awaitable[None]]


@dataclasses.dataclass
class WorkflowRuntime:
    """Live dependencies of one workflow execution."""

    execution_context: WorkspaceExecutionContext
    """Workspace scope used for every resource lookup made by nodes."""

    reply_sender: ReplySender | None = None
    """Reply to the event that triggered the workflow, when there is one."""

    target_sender: TargetSender | None = None
    """Send a message to an explicit person/group target through the same bot."""

    replies: list[platform_message.MessageChain] = dataclasses.field(default_factory=list)
    """Every message chain replied during the execution, for manual runs and tests."""

    depth: int = 0
    session_id: str = ''
    user_id: str = ''
    workflow_uuid: str = ''
    workflow_name: str = ''
    run_id: str = ''
    step_count: int = 0
    step_summaries: list[dict] = dataclasses.field(default_factory=list)
    """Bounded status labels for isolated scheduled runs, excluding step payloads."""
    api: typing.Callable[[str, dict, dict], typing.Awaitable[dict]] | None = None
    """Invoke one operation of the Execution API as this run."""
    step_operations: typing.Callable[[], list[dict]] | None = None
    """Operations the "use LangBot" step may choose from."""
    operations: frozenset[str] = frozenset()
    """Workspace operations the saved definition may use."""
    state: typing.Any = None
    """The memory of this run, behind the state operations."""
    pause: typing.Callable[[], typing.Any] | None = None
    """While waiting for a person, let their other messages run."""
    idle: typing.Callable[[], typing.Any] | None = None
    """While waiting for a person, the bot is free for other events."""
    ask_tester: typing.Callable[[dict, float], typing.Awaitable[dict]] | None = None
    """In an interactive test run, show a question to the tester and wait for the answer."""
    handoff: dict | None = None
    test: bool = False
    simulate: bool = False
    """Test runs do not change anything outside: requests and tools are simulated."""
    test_history: list | None = None
    """What was said earlier in a test conversation."""
    memory: dict | None = None
    """Remembered values a test run starts from; the run leaves its own here."""
    envelope: typing.Callable[[], typing.Any] | None = None
    """The Agent envelope of the platform event that started the workflow."""
    delivery: dict | None = None
    """What an Agent needs to answer the user itself, with streaming and files."""
    call: typing.Callable[[str, str, str, bool], typing.Awaitable[dict]] | None = None
    """Run a chat, workflow or plugin processor and return what it answered."""
    message: typing.Any = None
    """The message context the workflow started with."""
    failures: dict[int, str] = dataclasses.field(default_factory=dict)
    """Exception class of each failed step, by its position in the run."""
    recorded: bool = False
    """A called processor already put this conversation into the message records."""
    dispatch: typing.Callable[[dict], typing.Awaitable[None]] | None = None
    """Nesting depth of call_workflow invocations."""
    platform_session: dict | None = None
    """Host-frozen event context for platform and event actions, shaped like an Agent run session."""
    sandbox_scope: str | SharedSandbox | None = dataclasses.field(default=None, repr=False)
    """Trusted schedule scope or the live sandbox passed to this run by its parent."""
    agent_caller: RequestContext | None = dataclasses.field(default=None, repr=False)
    """Original authenticated caller, only bound by the live API. Never derived from graph data."""
    agent_requests: dict[int, str] = dataclasses.field(default_factory=dict)
    """Step sequence to request ID for dispatches already checkpointed in this execution."""

    def prepare_sandbox(self, workspace_uuid: str, run_id: str, *, share: bool) -> SharedSandbox | None:
        """Return only a sandbox this run owns and must release. Allocation stays lazy."""
        if isinstance(self.sandbox_scope, str):
            self.sandbox_scope = SharedSandbox(workspace_uuid, self.sandbox_scope)
        elif self.sandbox_scope is not None and not self.run_id:
            self.sandbox_scope.require_workspace(workspace_uuid)
        else:
            # A new top-level execution must never inherit an earlier turn's files.
            self.sandbox_scope = SharedSandbox.for_workflow(workspace_uuid, run_id) if share else None
            return self.sandbox_scope
        return None

    async def reply(self, chain: platform_message.MessageChain, quote_origin: bool = False) -> str | None:
        if self.reply_sender is not None:
            reason = await self.reply_sender(chain, quote_origin)
            if reason:
                return reason
        self.replies.append(chain)
        return None

    async def send(self, target_type: str, target_id: str, chain: platform_message.MessageChain) -> None:
        if self.target_sender is None:
            raise RuntimeError('This workflow execution has no bot to send messages through')
        await self.target_sender(target_type, target_id, chain)
