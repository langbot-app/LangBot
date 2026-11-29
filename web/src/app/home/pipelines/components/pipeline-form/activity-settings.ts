type Values = Record<string, unknown>;

export function activitySettings(values: Values) {
  const knowledge = values['activity-knowledge'] !== false;
  const tool = values['activity-tool'] !== false;
  return {
    'activity-enabled':
      Boolean(values['activity-enabled']) && (knowledge || tool),
    'activity-knowledge': knowledge,
    'activity-tool': tool,
    'activity-show-source': Boolean(values['activity-show-source']),
  };
}

export function toggleActivity(
  values: Values,
  name: keyof ReturnType<typeof activitySettings>,
  checked: boolean,
) {
  const next = { ...activitySettings(values), [name]: checked };
  if (name === 'activity-enabled') {
    next['activity-knowledge'] = checked;
    next['activity-tool'] = checked;
  } else if (name === 'activity-knowledge' || name === 'activity-tool') {
    next['activity-enabled'] =
      next['activity-knowledge'] || next['activity-tool'];
  }
  return { ...values, ...next };
}
