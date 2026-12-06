/**
 * Runner values a newly configured Chat starts from: the Runner schema
 * defaults, with model thinking hidden. Mirrors Core's
 * `PipelineService.new_chat_runner_defaults` so a Runner picked in the
 * WebUI (Chat page or wizard) gets the same default as one Core fills in.
 */
export function withNewChatRunnerDefaults(
  defaults: Record<string, unknown>,
  schema: ReadonlyArray<{ name: string }>,
): Record<string, unknown> {
  return schema.some((item) => item.name === 'remove-think')
    ? { ...defaults, 'remove-think': true }
    : defaults;
}
