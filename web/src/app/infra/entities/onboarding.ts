import type { I18nObject } from '@/app/infra/entities/common';

/**
 * Scenario preset ids served by ``GET /api/v1/onboarding/scenarios``. Open on
 * purpose: Core adds scenarios as YAML files and the wizard renders any of them
 * from the flags below, never from a hard-coded id.
 */
export type OnboardingScenarioId = string;

export interface OnboardingQuestion {
  key: string;
  type: 'text' | 'textarea' | 'select' | 'multiselect' | 'boolean';
  label: I18nObject;
  placeholder?: I18nObject;
  options?: { value: string; label: I18nObject }[];
  default?: string;
  required: boolean;
}

export interface OnboardingScenario {
  id: OnboardingScenarioId;
  order: number;
  label: I18nObject;
  description: I18nObject;
  highlights: I18nObject[];
  chat_types: ('person' | 'group')[];
  requires: {
    owner_binding: boolean;
    knowledge_base: 'none' | 'optional' | 'recommended';
    /** The bot can be limited to chosen groups. */
    group_allowlist?: boolean;
  };
  questions: OnboardingQuestion[];
  capabilities: { box: boolean; web_search: boolean; langbot_models: boolean };
}

export interface OnboardingScenarioRequest {
  bot_uuid: string;
  pipeline_uuid: string;
  answers: Record<string, string>;
  owner_session_id?: string;
  group_session_ids?: string[];
  knowledge_base_uuids?: string[];
  /** Locale of the generated prompt, e.g. `zh_Hans`; defaults to the Workspace's. */
  language?: string;
}

export interface OnboardingSummaryItem {
  kind: string;
  label: I18nObject;
  detail: I18nObject;
}

export interface OnboardingScenarioPreview {
  summary: OnboardingSummaryItem[];
  warnings: I18nObject[];
  pipeline_config: Record<string, unknown>;
  extensions_preferences: Record<string, unknown> & {
    workspace_operations?: string[];
  };
  message_policy: {
    trigger?: {
      'access-control'?: { mode?: string; whitelist?: string[] };
      'group-respond-rules'?: { at?: boolean; prefix?: string[] };
    };
    safety?: Record<string, unknown>;
  } & Record<string, unknown>;
  pipeline_will_be_created: boolean;
}

export interface OnboardingScenarioApplyResult {
  pipeline_uuid: string;
  bot_uuid: string;
  summary: OnboardingSummaryItem[];
  pipeline_created: boolean;
}
