import type { LibraryWorkflow } from '@/app/infra/entities/space-share';

type T = (key: string, options?: Record<string, unknown>) => string;

export const TRIGGER_KINDS = [
  'message',
  'command',
  'schedule',
  'event',
  'webhook',
] as const;

export function triggerLabel(t: T, kind: string): string {
  return (TRIGGER_KINDS as readonly string[]).includes(kind)
    ? t(`workflows.triggers.kinds.${kind}`)
    : kind;
}

export function requirementLabel(t: T, requirement: string): string {
  return t(`workflows.market.requirements.${requirement}`, {
    defaultValue: requirement,
  });
}

/** "/weather" for command templates, the trigger kinds otherwise. */
export function triggerSummary(t: T, item: LibraryWorkflow): string[] {
  const commands = (item.summary?.commands ?? []).map((name) => `/${name}`);
  const others = (item.summary?.triggers ?? [])
    .filter((kind) => kind !== 'command' || commands.length === 0)
    .map((kind) => triggerLabel(t, kind));
  return [...commands, ...others];
}
