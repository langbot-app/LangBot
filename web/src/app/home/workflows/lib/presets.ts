import type { WorkflowGraph } from '@/app/infra/entities/api';

export type WorkflowPreset = 'blank' | 'intent' | 'keyword' | 'api';

export const WORKFLOW_PRESETS: WorkflowPreset[] = [
  'blank',
  'intent',
  'keyword',
  'api',
];

type T = (key: string) => string;

/** Starter graphs offered when a workflow is created. */
export function presetGraph(
  preset: WorkflowPreset,
  t: T,
  agent: Record<string, unknown> = { runner: { id: '' }, runner_config: {} },
  instruct: (text: string) => Record<string, unknown> = () => agent,
): WorkflowGraph {
  const start = {
    id: 'start',
    type: 'start' as const,
    name: '',
    config: { type: 'message' },
  };
  switch (preset) {
    case 'intent':
      return {
        nodes: [
          start,
          {
            id: 'classify_1',
            type: 'classify',
            name: t('workflows.presets.intent.classify'),
            config: {
              model_uuid: '',
              input: '{{ trigger.text }}',
              categories: [
                {
                  id: 'c1',
                  label: t('workflows.presets.intent.categoryA'),
                  description: '',
                },
              ],
            },
          },
          {
            id: 'agent_1',
            type: 'agent',
            name: t('workflows.steps.agent'),
            config: {
              agent,
              input: '{{ trigger.text }}',
              deliver: 'collect',
              use_history: true,
              fields: [],
            },
          },
          {
            id: 'reply_1',
            type: 'reply',
            name: t('workflows.steps.reply'),
            config: { text: '{{ agent_1.text }}' },
          },
          {
            id: 'reply_2',
            type: 'reply',
            name: t('workflows.steps.reply'),
            config: { text: t('workflows.presets.intent.otherReply') },
          },
        ],
        edges: [
          { from: 'start', to: 'classify_1' },
          { from: 'classify_1', branch: 'c1', to: 'agent_1' },
          { from: 'agent_1', to: 'reply_1' },
          { from: 'classify_1', branch: 'else', to: 'reply_2' },
        ],
      };
    case 'keyword':
      return {
        nodes: [
          start,
          {
            id: 'condition_1',
            type: 'condition',
            name: t('workflows.presets.keyword.condition'),
            config: {
              cases: [
                {
                  id: 'case1',
                  label: t('workflows.presets.keyword.caseLabel'),
                  match: 'any',
                  rules: [
                    {
                      left: '{{ trigger.text }}',
                      op: 'contains',
                      right: t('workflows.presets.keyword.keyword'),
                    },
                  ],
                },
              ],
            },
          },
          {
            id: 'reply_1',
            type: 'reply',
            name: t('workflows.steps.reply'),
            config: { text: t('workflows.presets.keyword.answer') },
          },
        ],
        edges: [
          { from: 'start', to: 'condition_1' },
          { from: 'condition_1', branch: 'case1', to: 'reply_1' },
        ],
      };
    case 'api':
      return {
        nodes: [
          start,
          {
            id: 'http_1',
            type: 'http',
            name: t('workflows.presets.api.http'),
            config: {
              method: 'GET',
              url: 'https://example.com/api?q={{ trigger.text }}',
              headers: [],
              body: '',
              timeout: 15,
              on_error: 'stop',
            },
          },
          {
            id: 'agent_1',
            type: 'agent',
            name: t('workflows.presets.api.llm'),
            config: {
              agent: instruct(t('workflows.presets.api.instructions')),
              input: t('workflows.presets.api.prompt'),
              deliver: 'collect',
              use_history: false,
              fields: [],
            },
          },
          {
            id: 'reply_1',
            type: 'reply',
            name: t('workflows.steps.reply'),
            config: { text: '{{ agent_1.text }}' },
          },
        ],
        edges: [
          { from: 'start', to: 'http_1' },
          { from: 'http_1', to: 'agent_1' },
          { from: 'agent_1', to: 'reply_1' },
        ],
      };
    default:
      // Blank: only the trigger; steps are added from the canvas.
      return { nodes: [start], edges: [] };
  }
}
