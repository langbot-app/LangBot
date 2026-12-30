import type { TFunction } from 'i18next';
import {
  eventPatternCovers,
  eventPatternLabel,
} from '../components/event-patterns/event-pattern-groups';
import { routeConditionSummary } from './components/bot-form/message-policy';
import {
  findRouteConflicts,
  orderedRoutes,
} from './components/bot-form/route-order';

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

function condition(binding: EventBinding, afterMessage: boolean, t: TFunction) {
  const event = binding.event_pattern;
  if (!event) return t('bots.dryRunEventType') + ' —';
  const filters = binding.filters ?? [];
  if (event !== 'message.received') {
    const label = eventPatternLabel(event, t);
    return filters.length
      ? label + ' · ' + routeConditionSummary(binding, t)
      : label;
  }
  if (!filters.length)
    return t(
      afterMessage ? 'botBindings.otherMessages' : 'bots.routeSummary.always',
    );
  return filters
    .map((filter) => {
      if (filter.field === 'message_text' && typeof filter.value === 'string') {
        if (filter.operator === 'contains')
          return t('botBindings.contains', { value: filter.value });
        if (filter.operator === 'starts_with')
          return t('botBindings.startsWith', { value: filter.value });
      }
      if ((filter.operator ?? 'eq') === 'eq') {
        if (filter.field === 'chat_id')
          return t('botBindings.chatId', { value: String(filter.value) });
        if (filter.field === 'chat_type' && filter.value === 'group')
          return t('bots.sessionTypeGroup');
        if (filter.field === 'chat_type' && filter.value === 'person')
          return t('bots.sessionTypePerson');
        if (filter.field === 'is_at_bot' && filter.value === true)
          return t('botBindings.mentioned');
      }
      return routeConditionSummary({ ...binding, filters: [filter] }, t);
    })
    .join(' · ');
}

export function describeRoutes(routes: EventBinding[], t: TFunction) {
  // Older list responses may carry a target without its event pattern.
  const bindings = routes.map((binding) =>
    binding.event_pattern ? binding : { ...binding, event_pattern: '' },
  );
  const ordered = orderedRoutes(bindings, true);
  const ranks = new Map(ordered.map(({ index }, i) => [index, i + 1]));
  const blocked = new Map(
    findRouteConflicts(bindings, true).map((c) => [
      c.shadowedIndex,
      ranks.get(c.winnerIndex),
    ]),
  );
  let hasMessage = false;
  return ordered.map(({ binding, index }, position) => {
    const label = condition(
      binding,
      hasMessage && !blocked.has(index) && binding.enabled !== false,
      t,
    );
    if (
      binding.enabled !== false &&
      eventPatternCovers(binding.event_pattern, 'message.received')
    )
      hasMessage = true;
    const note = binding.description?.trim();
    return {
      binding,
      ruleId: binding.id,
      disabled: binding.enabled === false,
      position,
      label,
      note:
        note !== label &&
        note !== t('bots.routeNote.templatePerson') &&
        note !== t('bots.routeNote.templateGroup')
          ? note
          : undefined,
      blockedBy: blocked.get(index),
    };
  });
}

export type IncomingBindings = Pick<
  Bot,
  'event_bindings' | 'plugin_processors' | 'command_settings'
>;

export function incomingLabels(
  bot: IncomingBindings,
  id: string,
  t: TFunction,
) {
  const labels = describeRoutes(bot.event_bindings ?? [], t)
    .filter(
      ({ binding }) =>
        binding.target_type !== 'discard' && binding.target_uuid === id,
    )
    .map(({ label, disabled, blockedBy }) =>
      disabled
        ? label + ' · ' + t('bots.disabledBindings')
        : blockedBy
          ? label + ' · ' + t('botBindings.blocked')
          : label,
    );
  const command = bot.command_settings?.processors?.find(
    (item) => item.processor_uuid === id,
  );
  const listener = bot.plugin_processors?.find(
    (item) => item.processor_uuid === id,
  );
  if (command)
    labels.push(
      t('botBindings.commands') +
        (command.enabled === false || bot.command_settings?.enabled === false
          ? ' · ' + t('bots.disabledBindings')
          : ''),
    );
  if (listener)
    labels.push(
      t('botBindings.parallel') +
        (listener.enabled === false ? ' · ' + t('bots.disabledBindings') : ''),
    );
  return labels;
}
