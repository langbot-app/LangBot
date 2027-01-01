interface ModelReasoningInfo {
  reasoning_capabilities?: { supported?: boolean };
}

export function modelSupportsReasoning(
  model: ModelReasoningInfo | undefined,
): boolean {
  return model?.reasoning_capabilities?.supported === true;
}
