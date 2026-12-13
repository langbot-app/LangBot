export const KNOWLEDGE_MODE = 'knowledge-retrieval-mode';

export function hasBoundKnowledgeBases(value: unknown): boolean {
  return (
    Array.isArray(value) &&
    value.some(
      (id) =>
        typeof id === 'string' &&
        !['', '__none__', '__none'].includes(id.trim()),
    )
  );
}

// An existing Runner without a policy may delegate to AgenticRAG. Only
// initialize a policy when first adding a capable Runner to this processor.
export function retrievalPolicyForRunner(
  kind: 'agent' | 'pipeline',
  supported: boolean | undefined,
  stored?: Record<string, unknown>,
): Record<string, unknown> {
  if (stored) {
    return KNOWLEDGE_MODE in stored
      ? { [KNOWLEDGE_MODE]: stored[KNOWLEDGE_MODE] }
      : {};
  }
  if (!supported) return {};
  return { [KNOWLEDGE_MODE]: kind === 'agent' ? 'agentic' : 'automatic' };
}
