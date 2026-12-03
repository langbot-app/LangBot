import type { WorkflowGraph } from '@/app/infra/entities/api';
import type { I18nObject } from '@/app/infra/entities/common';

// LANG-439: sharing Skills / remote MCP servers / prompts to LangBot Space and
// using the Space prompt library from Pipeline and Agent configuration.

export type PromptKind = 'messaging' | 'agent';

export interface PromptMessage {
  role: string;
  content: string;
}

export interface LibraryPrompt {
  prompt_id: string;
  author: string;
  name: string;
  kind: PromptKind;
  label: I18nObject;
  description: I18nObject;
  language: string;
  tags: string[] | null;
  messages: PromptMessage[];
  variables: { name: string; description?: string }[] | null;
  /** Other language versions of `messages`, keyed by locale (LANG-439). */
  translations?: Record<string, { messages: PromptMessage[] }> | null;
  version: number;
  use_count: number;
  favorite_count: number;
}

export interface SpaceShareContext {
  space_connected: boolean;
  has_creator_profile: boolean;
  creator_slug: string | null;
  space_web_url: string;
}

export interface ShareFinding {
  kind: string;
  severity: 'block' | 'warn';
  where: string;
  excerpt: string;
}

/** An item the bound LangBot Account already published (LANG-439). */
export interface SpaceOwnedItem {
  item_type: 'prompt' | 'skill' | 'mcp' | 'workflow';
  item_id: string;
  author: string;
  name: string;
  label: Record<string, string>;
  description: Record<string, string>;
  version: number;
  status: 'live' | 'unlisted';
  kind?: string;
  updated_at: string;
}

export interface ShareMetadata {
  mode?: 'new' | 'update';
  name: string;
  label: Record<string, string>;
  description: Record<string, string>;
  tags: string[];
  changelog?: string;
  /** Data URL of the listing icon; Skills and MCP servers only (LANG-801). */
  icon?: string;
}

export interface MCPRequiredInput {
  name: string;
  label: string;
  description: string;
  secret: boolean;
  required: boolean;
}

export interface MCPSharePreview {
  payload: {
    mode: string;
    url: string;
    headers: Record<string, string>;
    required_inputs: MCPRequiredInput[];
    tools: { name: string; description: string }[];
    readme: string;
  };
  redactions: { where: string; placeholder: string }[];
}

export interface ContentSubmissionResult {
  submission: {
    uuid: string;
    item_id: string;
    status: string;
    review_status: string;
    version: number;
  };
  agent_review: boolean;
}

export interface MyContentSubmission {
  uuid: string;
  item_type: 'skill' | 'mcp' | 'prompt' | 'workflow';
  item_id: string;
  name: string;
  version: number;
  label: I18nObject;
  status: 'pending' | 'approved' | 'rejected' | 'withdrawn';
  review_status: string;
  reject_reason: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

/** What a template-market workflow needs and does (computed by Space, LANG-816). */
export interface LibraryWorkflowSummary {
  triggers: string[];
  commands?: string[];
  steps: string[];
  step_count: number;
  requirements: string[];
  settings: { key: string; label: string; type: string }[];
}

/** A workflow in the LangBot Space template market (LANG-816). */
export interface LibraryWorkflow {
  workflow_id: string;
  author: string;
  name: string;
  label: Record<string, string>;
  description: Record<string, string>;
  language: string;
  tags: string[] | null;
  emoji: string;
  timezone?: string;
  /** Only in detail responses. */
  graph?: WorkflowGraph;
  summary: LibraryWorkflowSummary;
  version: number;
  use_count: number;
  created_at: string;
  updated_at: string;
}

export interface WorkflowSharePreview {
  payload: { graph: WorkflowGraph; emoji: string; schema: string };
  cleared: { node_id: string; field: string }[];
  findings: ShareFinding[];
}
