"""Validated action specifications for scheduled tasks."""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias

from langbot_plugin.api.entities.permissions import PluginOwner, ToolName
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator


class ScheduleTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')

    target_type: str = Field(min_length=1, max_length=32)
    target_id: str = Field(min_length=1, max_length=255)


class ResponseDelivery(BaseModel):
    model_config = ConfigDict(extra='forbid')

    mode: Literal['none', 'bot_target'] = 'none'
    condition: Literal['always', 'on_failure', 'on_non_empty'] = 'always'
    bot_uuid: str | None = None
    target: ScheduleTarget | None = None

    @model_validator(mode='after')
    def _target_required_for_bot_delivery(self):
        if self.mode == 'bot_target' and (not self.bot_uuid or self.target is None):
            raise ValueError('bot_uuid and target are required for bot_target delivery')
        if self.mode == 'none' and (self.bot_uuid is not None or self.target is not None):
            raise ValueError('bot_uuid and target require bot_target delivery')
        return self


SandboxScope = Annotated[str, Field(min_length=1, max_length=128, pattern=r'^[a-zA-Z0-9_.:-]+$')]


class AgentActionSpec(BaseModel):
    model_config = ConfigDict(extra='forbid')

    type: Literal['agent']
    sandbox_scope: SandboxScope | None = None
    sandbox_group: SandboxScope | None = None
    agent_uuid: str = Field(min_length=1, max_length=255)
    prompt_template: str = Field(min_length=1, max_length=100_000)
    retrieval_query: str | None = Field(default=None, max_length=4096)
    """Optional task-only lookup text. Never conveys authority or a scope."""
    memory_scope: str | None = Field(default=None, pattern=r'^(card|project):[a-f0-9]{32}$')
    """Creator-local identifier, independent of file and process sharing."""
    requested_tools: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=32
    )
    requested_tool_sources: dict[ToolName, PluginOwner] = Field(default_factory=dict, max_length=25)
    conversation_mode: Literal['isolated', 'target_session'] = 'isolated'
    artifact_ids: list[str] = Field(default_factory=list)
    response_delivery: ResponseDelivery = Field(default_factory=ResponseDelivery)

    def history_text(self, text: str) -> str | None:
        """Task inputs and their derivatives are private even when the task is visible."""
        return None if self.artifact_ids else text or None

    @model_validator(mode='after')
    def _isolated_sandbox(self):
        shared = self.sandbox_scope or self.sandbox_group
        if self.artifact_ids and shared:
            raise ValueError('File inputs require a private task workspace')
        if self.memory_scope and not self.requested_tool_sources:
            raise ValueError('A memory scope requires explicitly delegated tools')
        if self.sandbox_scope and self.sandbox_group:
            raise ValueError('Choose either sandbox_scope or sandbox_group')
        if (shared or self.artifact_ids) and (
            self.conversation_mode != 'isolated' or self.response_delivery.mode != 'none'
        ):
            raise ValueError('Task files and shared sandboxes require an isolated Agent task without bot delivery')
        if self.requested_tool_sources and (
            not self.sandbox_scope or not self.requested_tool_sources.keys() <= set(self.requested_tools)
        ):
            raise ValueError('Tool sources require a sandbox and corresponding requested tools')
        return self


class BotMessageActionSpec(BaseModel):
    model_config = ConfigDict(extra='forbid')

    type: Literal['bot_message']
    bot_uuid: str = Field(min_length=1, max_length=255)
    target: ScheduleTarget
    message_chain: list[dict] | dict


class RouteProcessor(BaseModel):
    """Use the processor the bot's ``message.received`` route picks for the conversation."""

    model_config = ConfigDict(extra='forbid')

    mode: Literal['route'] = 'route'


class AgentProcessor(BaseModel):
    """Use one Agent regardless of the bot's routes."""

    model_config = ConfigDict(extra='forbid')

    mode: Literal['agent']
    agent_uuid: str = Field(min_length=1, max_length=255)


class PipelineProcessor(BaseModel):
    """Use one Chat regardless of the bot's routes."""

    model_config = ConfigDict(extra='forbid')

    mode: Literal['pipeline']
    pipeline_uuid: str = Field(min_length=1, max_length=255)


class ReminderSpec(BaseModel):
    """What only a reminder created inside a chat carries; written by the service."""

    model_config = ConfigDict(extra='forbid')

    # Who asked for it, and their own words, for explainability (event data only).
    creator_id: str | None = Field(default=None, max_length=255)
    user_request_excerpt: str | None = Field(default=None, max_length=200)
    # How many reminder-triggered runs led to this one.
    chain_depth: int = Field(default=0, ge=0, le=100)
    expires_at: str | None = None
    # Open-ended repetition stays silent during the Workspace's quiet hours.
    quiet_hours: bool = False


class ConversationActionSpec(BaseModel):
    """Let a bot proactively do something in one conversation when the task is due.

    The task enters the conversation as a ``schedule.triggered`` system event;
    ``instruction`` is never sent as a user message.
    """

    model_config = ConfigDict(extra='forbid')

    type: Literal['conversation']
    bot_uuid: str = Field(min_length=1, max_length=255)
    target: ScheduleTarget
    processor: Annotated[RouteProcessor | AgentProcessor | PipelineProcessor, Field(discriminator='mode')] = Field(
        default_factory=RouteProcessor
    )
    instruction: str = Field(min_length=1, max_length=100_000)
    allow_skip: bool = True
    # Set by the service from the caller, never trusted from input: only a
    # member's instruction is placed among the Runner's developer instructions.
    instruction_author: Literal['member', 'agent', 'end_user'] = 'member'
    # Present only on reminders; set by the service, never trusted from input.
    reminder: ReminderSpec | None = None

    @model_validator(mode='after')
    def _conversation_target(self):
        if self.target.target_type not in {'group', 'person'}:
            raise ValueError('target.target_type must be group or person')
        return self


class WorkflowActionSpec(BaseModel):
    model_config = ConfigDict(extra='forbid')

    type: Literal['workflow']
    sandbox_scope: SandboxScope | None = None
    sandbox_group: SandboxScope | None = None
    workflow_uuid: str = Field(min_length=1, max_length=255)
    start_step_id: str | None = Field(default=None, min_length=1, max_length=255)
    bot_uuid: str | None = Field(default=None, max_length=255)
    targets: list[dict] = Field(default_factory=list)
    input_text: str | None = Field(default=None, min_length=1, max_length=100_000)
    expected_updated_at: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode='after')
    def _isolated_message(self):
        if self.sandbox_scope and self.sandbox_group:
            raise ValueError('Choose either sandbox_scope or sandbox_group')
        if self.input_text is not None:
            if (
                not self.input_text.strip()
                or self.bot_uuid is not None
                or self.targets
                or self.start_step_id is not None
            ):
                raise ValueError('Workflow input needs a non-empty message and an isolated message start')
        elif self.sandbox_scope is not None or self.sandbox_group is not None:
            raise ValueError('Shared sandboxes require input_text')
        elif self.expected_updated_at is not None:
            raise ValueError('expected_updated_at requires input_text')
        return self


class PluginHandlerActionSpec(BaseModel):
    model_config = ConfigDict(extra='forbid')

    type: Literal['plugin_handler']
    installation_uuid: str = Field(min_length=1, max_length=255)
    handler_key: str = Field(min_length=1, max_length=255)
    payload: dict = Field(default_factory=dict)


class BoxScriptActionSpec(BaseModel):
    model_config = ConfigDict(extra='forbid')

    type: Literal['box_script']
    language: Literal['bash', 'python']
    script_body: str = Field(min_length=1, max_length=1_000_000)
    secret_refs: list[str] = Field(default_factory=list)
    box_profile: str | None = None
    output_policy: dict = Field(default_factory=dict)


ActionSpec: TypeAlias = Annotated[
    AgentActionSpec
    | BotMessageActionSpec
    | ConversationActionSpec
    | WorkflowActionSpec
    | PluginHandlerActionSpec
    | BoxScriptActionSpec,
    Field(discriminator='type'),
]

ACTION_SPEC_ADAPTER = TypeAdapter(ActionSpec)


def validate_action_spec(value: ActionSpec | dict) -> ActionSpec:
    return ACTION_SPEC_ADAPTER.validate_python(value)


__all__ = [
    'ActionSpec',
    'ACTION_SPEC_ADAPTER',
    'AgentActionSpec',
    'BotMessageActionSpec',
    'AgentProcessor',
    'BoxScriptActionSpec',
    'ConversationActionSpec',
    'PluginHandlerActionSpec',
    'ResponseDelivery',
    'RouteProcessor',
    'ScheduleTarget',
    'WorkflowActionSpec',
    'validate_action_spec',
]
