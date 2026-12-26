function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

/** Mirrors the Core runner ID parser. Treat a node name containing dots as one key. */
export function isRuntimeRunnerId(value: unknown): boolean {
  return (
    typeof value === 'string' &&
    /^runtime:[A-Za-z0-9][A-Za-z0-9._-]{0,62}\/[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/.test(
      value,
    )
  );
}

/** Only unambiguous current containers may hydrate editor defaults. */
export function isCurrentPipelineConfig(config: unknown): boolean {
  if (!record(config) || !record(config.ai) || !record(config.ai.runner))
    return false;
  const ai = config.ai;
  const runner = ai.runner as Record<string, unknown>;
  if (
    Object.keys(ai).some((key) => !['runner', 'runner_config'].includes(key)) ||
    Object.keys(runner).some(
      (key) => !['id', 'expire-time', 'group-context'].includes(key),
    ) ||
    typeof runner.id !== 'string' ||
    !['undefined', 'string'].includes(typeof runner['group-context']) ||
    (typeof runner['group-context'] === 'string' &&
      !['member', 'group'].includes(runner['group-context']))
  )
    return false;

  // The canonical current default has no selected runner yet. Do not confuse
  // it with a legacy selector or an orphaned configuration needing review.
  if (runner.id === '')
    return (
      record(ai.runner_config) && Object.keys(ai.runner_config).length === 0
    );

  if (isRuntimeRunnerId(runner.id)) {
    return record(ai.runner_config) && record(ai.runner_config[runner.id]);
  }
  return runner.id.startsWith('plugin:');
}
