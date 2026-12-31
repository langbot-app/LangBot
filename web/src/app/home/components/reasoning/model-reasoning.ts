interface ModelReasoningInfo {
  reasoning_capabilities?: { supported?: boolean };
}

export function hasModelReasoningAbility(
  model: ModelReasoningInfo | undefined,
): boolean {
  return model?.reasoning_capabilities?.supported === true;
}
