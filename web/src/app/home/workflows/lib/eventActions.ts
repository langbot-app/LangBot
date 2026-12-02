import type {
  AgentPlatformTool,
  WorkflowStep,
  WorkflowStepType,
} from '@/app/infra/entities/api';
import { triggerOf } from './flow';
import { STANDARD_EVENTS } from './platform';

/** Event actions with a step of their own: replies follow the bot's policy, questions branch. */
const OWN_STEP: Record<string, WorkflowStepType> = {
  event_reply: 'reply',
  request_interaction: 'ask',
};

export interface EventAction {
  tool: AgentPlatformTool;
  type: WorkflowStepType;
  config: Record<string, unknown>;
  /** No running bot's platform can do it. */
  unsupported: boolean;
}

/** Events these starts listen to. */
function eventsOf(starts: WorkflowStep[]): string[] {
  return starts.flatMap((start) => {
    const trigger = triggerOf(start);
    if (trigger.type === 'message' || trigger.type === 'command')
      return ['message.received'];
    return trigger.type === 'event' ? ((trigger.events as string[]) ?? []) : [];
  });
}

const glob = (pattern: string, event: string) =>
  new RegExp(
    `^${pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*')}$`,
  ).test(event);

function offers(events: string[], patterns: string[]) {
  const concrete = events.flatMap((event) =>
    event.includes('*')
      ? ['message.received', ...STANDARD_EVENTS].filter((name) =>
          glob(event, name),
        )
      : [event],
  );
  return concrete.some((event) =>
    patterns.some((pattern) => glob(pattern, event)),
  );
}

/** Values a new step of this action starts with. */
function defaults(tool: AgentPlatformTool) {
  const schema = tool.parameters as {
    properties?: Record<string, { type?: string }>;
  };
  return Object.fromEntries(
    Object.entries(schema.properties ?? {}).flatMap<[string, unknown]>(
      ([key, field]) =>
        field.type === 'boolean'
          ? [[key, true]]
          : key === 'duration'
            ? [[key, '600']]
            : [],
    ),
  );
}

/** What the events of these starts let a workflow do. */
export function eventActions(
  starts: WorkflowStep[],
  tools: AgentPlatformTool[],
  supports: (api: string) => boolean = () => true,
): EventAction[] {
  const events = eventsOf(starts);
  return tools
    .filter(
      (tool) =>
        tool.scope === 'event' &&
        (offers(events, tool.event_patterns) ||
          // Platform events such as entering a chat can be answered too.
          (tool.name === 'event_reply' && events.length > 0)),
    )
    .map((tool) => ({
      tool,
      type: OWN_STEP[tool.name] ?? 'platform',
      config: OWN_STEP[tool.name]
        ? {}
        : { action: tool.name, params: defaults(tool) },
      // Asking falls back to text where there are no buttons.
      unsupported:
        tool.name !== 'request_interaction' &&
        tool.name !== 'event_reply' &&
        tool.provided_by !== 'langbot' &&
        !supports(tool.api),
    }));
}
