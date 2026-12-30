import sqlalchemy as sa

from .base import Base
from ...persistence.media import MediaReferenceJSON


class AssistantConversation(Base):
    """Private management-assistant history and confirmation state."""

    __tablename__ = 'assistant_conversations'

    uuid = sa.Column(sa.String(36), primary_key=True)
    workspace_uuid = sa.Column(sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False)
    account_uuid = sa.Column(sa.String(36), sa.ForeignKey('users.uuid', ondelete='CASCADE'), nullable=False)
    revision = sa.Column(sa.Integer, nullable=False, default=0)
    status = sa.Column(sa.String(20), nullable=False, default='ready')
    approval_mode = sa.Column(sa.String(20), nullable=False, default='pre_approval')
    checkpoint_plan = sa.Column(sa.JSON, nullable=True)
    checkpoint_reason = sa.Column(sa.String(40), nullable=True)
    messages = sa.Column(MediaReferenceJSON, nullable=False, default=list)
    error = sa.Column(sa.Text, nullable=True)
    model_name = sa.Column(sa.String(255), nullable=True)
    model_uuid = sa.Column(sa.String(36), nullable=True)
    updated_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now())


class AssistantTurn(Base):
    """One assistant turn as it happened, kept for review and improvement under the Workspace retention."""

    __tablename__ = 'assistant_turns'

    uuid = sa.Column(sa.String(36), primary_key=True)
    workspace_uuid = sa.Column(sa.String(36), sa.ForeignKey('workspaces.uuid', ondelete='CASCADE'), nullable=False)
    account_uuid = sa.Column(sa.String(36), sa.ForeignKey('users.uuid', ondelete='CASCADE'), nullable=False)
    conversation_uuid = sa.Column(
        sa.String(36), sa.ForeignKey('assistant_conversations.uuid', ondelete='CASCADE'), nullable=False
    )
    revision = sa.Column(sa.Integer, nullable=False)
    #: What started it: message, approval, choice or continue.
    kind = sa.Column(sa.String(20), nullable=False)
    started_at = sa.Column(sa.DateTime, nullable=False)
    ended_at = sa.Column(sa.DateTime, nullable=False)
    #: The conversation status the turn ended in, and its error code.
    status = sa.Column(sa.String(20), nullable=False)
    error = sa.Column(sa.String(64), nullable=True)
    model_uuid = sa.Column(sa.String(36), nullable=True)
    model_name = sa.Column(sa.String(255), nullable=True)
    #: Short hashes of the system prompt and tool list the model saw last in this turn.
    prompt_version = sa.Column(sa.String(16), nullable=True)
    tools_version = sa.Column(sa.String(16), nullable=True)
    input_tokens = sa.Column(sa.Integer, nullable=False, default=0)
    output_tokens = sa.Column(sa.Integer, nullable=False, default=0)
    #: Model calls and tool calls in order, with timing and outcome.
    steps = sa.Column(sa.JSON, nullable=False, default=list)
    #: The messages this turn added, with untruncated (secret-redacted) tool results.
    messages = sa.Column(MediaReferenceJSON, nullable=False, default=list)
    feedback = sa.Column(sa.String(10), nullable=True)
    feedback_note = sa.Column(sa.Text, nullable=True)
    feedback_at = sa.Column(sa.DateTime, nullable=True)


sa.Index('ix_assistant_turns_workspace_started', AssistantTurn.workspace_uuid, AssistantTurn.started_at)
sa.Index('ix_assistant_turns_conversation', AssistantTurn.conversation_uuid)
