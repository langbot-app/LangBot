import type { Bot, EventBinding } from '@/app/infra/entities/api';

/** Count a shared processor once, including disabled bindings for impact checks. */
export function boundProcessorIds(bot: Bot) {
  return Array.from(
    new Set(
      [
        ...(bot.event_bindings ?? [])
          .filter(
            (binding) =>
              binding.target_type !== 'discard' &&
              binding.target_type !== 'event_processor',
          )
          .map((binding) => binding.target_uuid),
        ...(bot.plugin_processors ?? []).map(
          (binding) => binding.processor_uuid,
        ),
        ...(bot.command_settings?.processors ?? []).map(
          (binding) => binding.processor_uuid,
        ),
      ].filter(Boolean),
    ),
  );
}

/** The quick reply row already explains a plain Chat and the default private + mention pair. */
export function needsBindingSummary(bot: Bot, chatId?: string) {
  if (bot.plugin_processors?.length || bot.command_settings?.processors?.length)
    return true;
  const routes = bot.event_bindings ?? [];
  if (!routes.length) return false;
  if (
    !chatId ||
    routes.some(
      (b) =>
        b.enabled === false ||
        b.event_pattern !== 'message.received' ||
        b.target_uuid !== chatId,
    )
  )
    return true;
  if (routes.length === 1 && !routes[0].filters?.length) return false;
  const matches = (
    rule: EventBinding,
    field: string,
    value: string | boolean,
  ) =>
    rule.filters?.some(
      (f) =>
        f.field === field && (f.operator ?? 'eq') === 'eq' && f.value === value,
    );
  return !(
    routes.length === 2 &&
    routes.some(
      (b) => b.filters?.length === 1 && matches(b, 'chat_type', 'person'),
    ) &&
    routes.some(
      (b) =>
        b.filters?.length === 2 &&
        matches(b, 'chat_type', 'group') &&
        matches(b, 'is_at_bot', true),
    )
  );
}
