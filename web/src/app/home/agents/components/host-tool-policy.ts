/** Absence inherits the active Runner, including its legacy manual selection. */
export type HostToolPolicy = {
  allowed_tools?: string[];
  excluded_tools?: string[];
};

function names(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((name): name is string => typeof name === 'string')
    : [];
}

export function loadHostToolPolicy(
  config: Record<string, unknown>,
): HostToolPolicy {
  if ('allowed_tools' in config)
    return { allowed_tools: names(config.allowed_tools) };
  if ('excluded_tools' in config) {
    return Array.isArray(config.excluded_tools)
      ? { excluded_tools: names(config.excluded_tools) }
      : { allowed_tools: [] };
  }
  return {};
}

/** Project the current catalog for display without persisting that snapshot. */
export function hostToolSelection(
  policy: HostToolPolicy,
  runner: Record<string, unknown>,
  catalog: string[],
) {
  const automatic =
    policy.allowed_tools === undefined &&
    (policy.excluded_tools !== undefined ||
      runner['enable-all-tools'] !== false);
  const saved = automatic
    ? (policy.excluded_tools ?? [])
    : (policy.allowed_tools ?? names(runner.tools));
  const savedNames = new Set(saved);
  const selected = catalog.filter((name) => savedNames.has(name) !== automatic);
  return { automatic, selected };
}

/** Preserve unavailable entries across edits, e.g. a temporarily disabled plugin. */
export function editHostToolPolicy(
  policy: HostToolPolicy,
  catalog: string[],
  selected: string[],
  automatic: boolean,
): HostToolPolicy {
  const visible = new Set(catalog);
  const picked = new Set(selected);
  const key = automatic ? 'excluded_tools' : 'allowed_tools';
  const hidden = policy[key]?.filter((name) => !visible.has(name)) ?? [];
  const updated = catalog.filter((name) => picked.has(name) !== automatic);
  return { [key]: [...hidden, ...updated] };
}
