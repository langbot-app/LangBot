import type { I18nObject } from '@/app/infra/entities/common';
import type { AssistantTool } from './AssistantToolResult';
import type { DraftChanges } from './workflow-draft';

export type PendingCall = {
  name: string;
  arguments: Record<string, unknown>;
  operation?: {
    id: string;
    label?: Record<string, string>;
    risk?: 'read' | 'write' | 'dangerous';
    summary?: string;
  };
};

export type SetupPlan = {
  summary: string;
  fields: {
    key: string;
    label: string;
    control: 'radio' | 'select';
    selected: string;
    options: { id: string; label: string; description: string }[];
  }[];
};

export type Message = {
  role: string;
  content: string;
  tool?: AssistantTool;
  /** The turn that added it; what feedback is given on. */
  turn?: string;
};

export type Rating = 'up' | 'down';

export type TurnFeedback = { rating: Rating; note?: string | null };

/** Proposed contract: what waits for the member, enforced by the server. */
export type ApprovalMode = 'auto' | 'pre_approval' | 'checkpoint';

export type Conversation = {
  uuid: string;
  revision: number;
  status:
    | 'ready'
    | 'running'
    | 'approval'
    | 'checkpoint'
    | 'choice'
    | 'paused'
    | 'failed';
  messages: Message[];
  pending: PendingCall[];
  choice_plan: SetupPlan | null;
  error: string | null;
  model_name: string | null;
  model_uuid: string | null;
  /** Absent on servers that do not support approval modes yet. */
  approval_mode?: ApprovalMode;
  /** Writes approved in Checkpoint mode; matching later calls run on their own. */
  checkpoint_plan?:
    { name: string; arguments: Record<string, unknown> }[] | null;
  /**
   * Why a Checkpoint pause waits for the member. `initial_plan` asks to approve
   * a plan before anything runs; `out_of_plan_or_dangerous` asks again for steps
   * the approved plan does not cover. Absent on servers that only report `status`.
   */
  checkpoint_reason?: 'initial_plan' | 'out_of_plan_or_dangerous' | null;
  /** The member's ratings by turn; only in a conversation read by itself. */
  feedback?: Record<string, TurnFeedback>;
  /** Messages sent while it works, not read yet. */
  queued?: string[];
  /** The workflow draft it is writing. */
  draft?: DraftChanges | null;
  progress?: {
    text?: string;
    phase?: 'thinking' | 'tool';
    round?: number;
    tool?: Omit<AssistantTool, 'result'>;
  };
};

export type OperationLabel = I18nObject;
