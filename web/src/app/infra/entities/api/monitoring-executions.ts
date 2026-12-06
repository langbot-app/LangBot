export type ExecutionSource = 'agent' | 'pipeline' | 'event' | 'workflow';
export type ExecutionSourceFilter = 'all' | ExecutionSource;
export type ExecutionModeFilter = 'all' | 'real' | 'debug';
/** How the message was handled: AI, command, plugin hook or message policy. */
export type ExecutionHandling = 'ai' | 'command' | 'plugin' | 'policy';
export type ExecutionHandlingFilter = 'all' | ExecutionHandling;

export interface ExecutionUsage {
  input_tokens?: number | null;
  output_tokens?: number | null;
  total_tokens?: number | null;
}

export interface ExecutionRow {
  source: ExecutionSource;
  id: string;
  event_id: string | null;
  status: string;
  status_group:
    | 'completed'
    | 'failed'
    | 'running'
    | 'queued'
    | 'cancelled'
    | 'ignored'
    | string;
  title: string;
  input_preview?: string;
  /** How a workflow run started: message, command, event, schedule, webhook or workflow. */
  trigger?: string;
  event_type?: string;
  status_reason?: string | null;
  target_kind: 'agent' | 'pipeline' | 'processor' | string;
  target_id: string | null;
  target_name: string | null;
  bot_id: string | null;
  bot_name: string | null;
  pipeline_id: string | null;
  pipeline_name: string | null;
  runner_id: string | null;
  /** `runner:<id>`, `plugin:<author>/<name>` or `filtered:<stage>`; null for legacy rows. */
  handled_by?: string | null;
  /** Handling facts; absent on rows written before message policies. */
  handling?: ExecutionHandling | null;
  /** `bot` (bot default) or `route` (route override) for policy drops. */
  policy_layer?: 'bot' | 'route' | string | null;
  /** Policy rule that dropped the message, e.g. `rate-limit`. */
  policy_item?: string | null;
  command_kind?: 'builtin' | 'plugin' | 'processor' | string | null;
  command_name?: string | null;
  command_denied?: boolean | null;
  /** Lifecycle hook a plugin intercepted, e.g. `CommandSent`. */
  hook?: string | null;
  conversation_id: string | null;
  session_id: string | null;
  created_at_ms: number | null;
  started_at_ms: number | null;
  finished_at_ms: number | null;
  duration_ms: number | null;
  usage: ExecutionUsage | null;
  cost: Record<string, unknown> | null;
  queue_name: string | null;
  debug: boolean;
  has_error: boolean;
  platform?: string | null;
  user_id?: string | null;
  user_name?: string | null;
  /** A plugin's proactive send that no message triggered. */
  proactive_send?: boolean;
  /** Facts of a public plugin webhook request (`plugin.webhook.received`). */
  webhook?: ExecutionWebhookFacts;
}

export interface ExecutionWebhookFacts {
  plugin: string | null;
  webhook_name: string | null;
  method: string | null;
  path: string | null;
  /** HTTP status LangBot returned to the caller. */
  response_status: number | null;
  error_code: string | null;
  request_bytes: number | null;
  response_bytes: number | null;
}

/** Credential-free copy of a webhook request kept by LangBot. */
export interface WebhookRequestPreview {
  method?: string | null;
  path?: string;
  /** Parameter names only; values are always masked. */
  query?: Record<string, string>;
  /** Allowlisted headers (content type, user agent, event/delivery ids). */
  headers?: Record<string, string>;
  body_bytes?: number;
  /** Text bodies only, truncated to 4 KB. */
  body?: string;
  body_truncated?: boolean;
}

export interface ExecutionOverview {
  total: number;
  by_source: { agent: number; pipeline: number };
  by_status: Record<string, number>;
  completed: number;
  failed: number;
  running: number;
  queued: number;
  cancelled: number;
  ignored: number;
  waiting: number;
  success_rate: number | null;
  denominator: number;
  p50_duration_ms: number | null;
  p95_duration_ms: number | null;
  duration_sample: number;
  debug: number;
  real: number;
}

export interface TokenCoverage {
  total_tokens: number;
  calls: number;
  calls_with_usage: number;
}

export interface ExecutionSummary {
  executions: ExecutionOverview;
  tokens: TokenCoverage;
}

export interface ExecutionListResult {
  items: ExecutionRow[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
  summary: ExecutionSummary;
}

export interface PipelineMessageRow {
  id: string;
  timestamp: string;
  bot_id: string;
  bot_name: string;
  pipeline_id: string;
  pipeline_name: string;
  message_content: string;
  session_id: string;
  status: string;
  level: string;
  platform?: string | null;
  user_id?: string | null;
  user_name?: string | null;
  runner_name?: string | null;
  handled_by?: string | null;
  role?: string | null;
}

export interface ExecutionCallRow {
  id: string;
  timestamp: string;
  /** LLM/tool calls report a status; error records carry `error_type` instead. */
  status?: string | null;
  duration?: number | null;
  error_type?: string | null;
  error_message?: string | null;
  [key: string]: unknown;
}

export type ExecutionSection =
  | 'inputs'
  | 'outputs'
  | 'deliveries'
  | 'conversation'
  | 'related'
  | 'events'
  | 'llm_calls'
  | 'tool_calls'
  | 'errors';

export interface ExecutionDetailItem {
  id: string | number;
  timestamp_ms?: number | null;
  role?: string;
  origin?: string;
  event_type?: string;
  actor_name?: string;
  actor_id?: string;
  content?: unknown;
  attachments?: unknown[];
  status?: string;
  type?: string;
  sequence?: number;
  data?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
  delivery?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ExecutionDetailPage {
  items: ExecutionDetailItem[];
  has_more: boolean;
  next_offset: number;
}

/** Chat that triggered an execution; `id` is what routing `chat_id` matches. */
export interface ExecutionChat {
  type: 'group' | 'person' | null;
  id: string | null;
  name: string | null;
  sender_id: string | null;
  sender_name: string | null;
}

export interface ExecutionDetail {
  source: ExecutionSource;
  row: ExecutionRow;
  chat?: ExecutionChat | null;
  /** Totals for collapsed diagnostics, returned with the overview. */
  counts?: Partial<Record<ExecutionSection, number>>;
  pages: Partial<Record<ExecutionSection, ExecutionDetailPage>>;
  legacy_context: boolean;
}

export type AgentExecutionDetail = ExecutionDetail & { source: 'agent' };
export type PipelineExecutionDetail = ExecutionDetail & { source: 'pipeline' };

export interface InflightSnapshot {
  items: (ExecutionRow & { progress_event?: string })[];
  active_total: number;
  truncated: boolean;
}
export type InflightFrame =
  | { kind: 'snapshot'; data: InflightSnapshot }
  | { kind: 'heartbeat' | 'unavailable' };
