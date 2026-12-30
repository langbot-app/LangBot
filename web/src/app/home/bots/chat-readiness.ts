import type { Agent, EventBinding } from '@/app/infra/entities/api';
import { isCurrentPipelineConfig } from '../pipelines/pipeline-config-safety';

/** The default private and group rules share one Chat. Never guess between targets. */
export function singleChatId(bindings?: EventBinding[]): string | undefined {
  let id: string | undefined;
  for (const route of bindings ?? []) {
    if (
      route.enabled === false ||
      !['message.received', 'message.*', '*'].includes(route.event_pattern)
    )
      continue;
    if (
      route.target_type !== 'pipeline' ||
      !route.target_uuid ||
      (id && id !== route.target_uuid)
    )
      return undefined;
    id = route.target_uuid;
  }
  return id;
}

/** A missing detail response, or a legacy Chat, is not evidence of an empty Runner. */
export function hasMissingRunner(agent: Agent): boolean {
  if (agent.kind !== 'pipeline' || !isCurrentPipelineConfig(agent.config))
    return false;
  const ai = agent.config?.ai as { runner: { id: string } };
  return ai.runner.id === '';
}
