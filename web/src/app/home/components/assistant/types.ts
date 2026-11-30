import type { I18nObject } from '@/app/infra/entities/common';
import type { AssistantTool } from './AssistantToolResult';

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

export type Message = { role: string; content: string; tool?: AssistantTool };

export type Conversation = {
  uuid: string;
  revision: number;
  status: 'ready' | 'running' | 'approval' | 'choice' | 'paused' | 'failed';
  messages: Message[];
  pending: PendingCall[];
  choice_plan: SetupPlan | null;
  error: string | null;
  model_name: string | null;
  model_uuid: string | null;
  /** Messages sent while it works, not read yet. */
  queued?: string[];
  progress?: {
    text?: string;
    phase?: 'thinking' | 'tool';
    round?: number;
    tool?: Omit<AssistantTool, 'result'>;
  };
};

export type OperationLabel = I18nObject;
