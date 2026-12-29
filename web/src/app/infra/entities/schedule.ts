export type ScheduleStatus =
  'active' | 'paused' | 'completed' | 'needs_rebind' | 'archived';

export type ScheduleOwnerType = 'user' | 'plugin' | 'workflow' | 'conversation';
export type ScheduleActionType =
  | 'conversation'
  | 'agent'
  | 'bot_message'
  | 'plugin_handler'
  | 'workflow'
  | 'box_script';
export type ScheduleType = 'cron' | 'interval' | 'once';

export interface ScheduleTarget {
  target_type: string;
  target_id: string;
}

export interface ResponseDelivery {
  mode: 'none' | 'bot_target';
  condition: 'always' | 'on_failure' | 'on_non_empty';
  bot_uuid?: string | null;
  target?: ScheduleTarget | null;
}

export interface AgentActionSpec {
  type: 'agent';
  agent_uuid: string;
  prompt_template: string;
  conversation_mode: 'isolated' | 'target_session';
  sandbox_group?: string;
  sandbox_scope?: string;
  requested_tools?: string[];
  artifact_ids?: string[];
  response_delivery?: ResponseDelivery;
}

export interface BotMessageActionSpec {
  type: 'bot_message';
  bot_uuid: string;
  target: ScheduleTarget;
  message_chain: unknown;
}

/** The bot acts in one conversation when the task is due. */
export interface ConversationActionSpec {
  type: 'conversation';
  bot_uuid: string;
  target: ScheduleTarget;
  processor:
    | { mode: 'route' }
    | { mode: 'agent'; agent_uuid: string }
    | { mode: 'pipeline'; pipeline_uuid: string };
  instruction: string;
  allow_skip: boolean;
  instruction_author?: 'member' | 'agent' | 'end_user';
  /** Set on reminders an Agent created inside a chat. */
  reminder?: {
    creator_id?: string | null;
    user_request_excerpt?: string | null;
  } | null;
}

export interface WorkflowActionSpec {
  type: 'workflow';
  workflow_uuid: string;
  start_step_id?: string | null;
  input_text?: string | null;
  sandbox_group?: string;
  sandbox_scope?: string;
  targets?: Array<Record<string, unknown>>;
}

export type ScheduleActionSpec =
  | ConversationActionSpec
  | AgentActionSpec
  | BotMessageActionSpec
  | WorkflowActionSpec
  | Record<string, unknown>;

export interface RecentRun {
  status: string;
  scheduled_for?: string | null;
  status_reason?: string | null;
}

export interface ScheduledTask {
  schedule_version?: number;
  uuid: string;
  owner_type: ScheduleOwnerType;
  can_edit_sandbox_group?: boolean;
  owner_ref?: string | null;
  owner_plugin_id?: string | null;
  owner_key?: string | null;
  name: string;
  description?: string;
  enabled: boolean;
  manual_paused?: boolean;
  status: ScheduleStatus;
  archive_reason?: string | null;
  schedule_type: ScheduleType;
  cron_expression?: string | null;
  interval_seconds?: number | null;
  run_at?: string | null;
  timezone: string;
  remaining_runs?: number | null;
  misfire_policy?: string;
  concurrency_policy?: string;
  timeout_seconds?: number;
  retry_policy_json?: Record<string, unknown>;
  circuit_state?: 'closed' | 'open' | 'half_open' | string;
  consecutive_failures?: number;
  circuit_open_until?: string | null;
  action_type: ScheduleActionType;
  action_spec: ScheduleActionSpec;
  next_run_at?: string | null;
  last_run_at?: string | null;
  last_run_status?: string | null;
  recent_runs_json?: RecentRun[] | null;
  created_at?: string;
  updated_at?: string;
}

export interface ScheduledTaskRunTarget {
  uuid?: string;
  target_index: number;
  target_type?: string | null;
  target_id?: string | null;
  status?: string | null;
  workflow_execution_id?: string | null;
  monitoring_message_id?: string | null;
  status_reason?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface ScheduledTaskRun {
  uuid: string;
  task_uuid: string;
  occurrence_key?: string;
  trigger_source?: string;
  scheduled_for?: string;
  started_at?: string | null;
  finished_at?: string | null;
  status: string;
  error_bucket?: string | null;
  status_reason?: string | null;
  attempt?: number;
  agent_run_id?: string | null;
  monitoring_message_id?: string | null;
  result_summary?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  targets?: ScheduledTaskRunTarget[];
}

export interface SchedulePreview {
  next_runs: string[];
  warning?: string | null;
}
