import type { PipelineConfigStage } from '@/app/infra/entities/pipeline';
import type { PromptMessage } from '@/app/infra/entities/space-share';

export type PromptApplyMode = 'replace' | 'append';

const PROMPT_EDITOR_TYPE = 'prompt-editor';

/** Names of the prompt-editor fields a runner's config schema declares. */
export function promptFieldNames(stage?: PipelineConfigStage | null): string[] {
  return (stage?.config ?? [])
    .filter((item) => String(item.type) === PROMPT_EDITOR_TYPE)
    .map((item) => item.name);
}

function hasPromptContent(messages: PromptMessage[]): boolean {
  return messages.some((m) => (m.content || '').trim() !== '');
}

/**
 * Merge a library prompt into an existing prompt-editor value (LANG-439).
 * Append extends the current system prompt and adds extra few-shot turns at
 * the end; an empty current prompt is always replaced.
 */
export function mergePromptMessages(
  current: PromptMessage[] | undefined,
  incoming: PromptMessage[],
  mode: PromptApplyMode,
): PromptMessage[] {
  const existing = Array.isArray(current) ? current : [];
  if (mode === 'replace' || !hasPromptContent(existing)) return incoming;
  const [head, ...rest] = existing;
  const [incomingHead, ...incomingRest] = incoming;
  const system = {
    role: 'system',
    content: [head?.content || '', incomingHead?.content || '']
      .filter((s) => s.trim())
      .join('\n\n'),
  };
  return [system, ...rest, ...incomingRest];
}

/** `author/name` from the `prompt` deep-link parameter, or null if invalid. */
export function parsePromptRef(
  value: string | null,
): { author: string; name: string } | null {
  if (!value) return null;
  const parts = value.trim().split('/');
  if (parts.length !== 2) return null;
  const [author, name] = parts.map((p) => p.trim());
  const valid = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
  if (!valid.test(author) || !valid.test(name)) return null;
  return { author, name };
}
