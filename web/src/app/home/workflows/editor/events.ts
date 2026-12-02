import { useTranslation } from 'react-i18next';
import {
  eventGroupLabel,
  eventPatternLabel,
} from '@/app/home/components/event-patterns/event-pattern-groups';
import { EVENT_GROUPS, adapterEvents } from '../lib/platform';
import { useEditor } from './EditorContext';

export interface EventChoice {
  value: string;
  label: string;
  /** Platforms among your bots that send it. */
  note: string;
  unsupported: boolean;
}

/** Events a start can listen to, grouped, with the platforms that send them. */
export function useEventChoices() {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const platform = (name: string) => resources.adapters[name]?.label ?? name;
  const bots = [...new Set(resources.bots.map((bot) => bot.adapter))];
  const choice = (value: string): EventChoice => {
    const senders = bots.filter((name) =>
      resources.adapters[name]?.events.some(
        (event) =>
          event === value ||
          (value.endsWith('.*') && event.startsWith(value.slice(0, -1))),
      ),
    );
    return {
      value,
      label: value.endsWith('.*')
        ? t('workflows.starts.wholeGroup', {
            name: eventGroupLabel(value.slice(0, -2), t),
          })
        : eventPatternLabel(value, t),
      note: senders.map(platform).join(' · '),
      unsupported: bots.length > 0 && senders.length === 0,
    };
  };
  const groups = EVENT_GROUPS.map((group) => ({
    key: group.namespace,
    label: eventGroupLabel(group.namespace, t),
    events: [
      ...group.events,
      ...(group.events.length > 1 ? [`${group.namespace}.*`] : []),
    ].map(choice),
  }));
  const specific = adapterEvents(resources.adapters);
  if (specific.length)
    groups.push({
      key: '_adapter',
      label: t('workflows.triggers.event.adapterGroup'),
      events: specific.map((item) => ({
        ...choice(item.event),
        note: item.adapters.map(platform).join(' · '),
      })),
    });
  return groups;
}
