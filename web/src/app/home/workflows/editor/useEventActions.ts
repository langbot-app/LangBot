import { useCallback } from 'react';
import type { TFunction } from 'i18next';
import type { WorkflowStep } from '@/app/infra/entities/api';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { eventActions, type EventAction } from '../lib/eventActions';
import { useEditor } from './EditorContext';

/** Actions the events of some starts offer, given the platforms of your bots. */
export function useEventActions() {
  const { resources } = useEditor();
  return useCallback(
    (starts: WorkflowStep[]) => {
      const adapters = [...new Set(resources.bots.map((bot) => bot.adapter))];
      return eventActions(
        starts,
        resources.platformTools,
        (api) =>
          !adapters.length ||
          adapters.some((name) => resources.adapters[name]?.apis.includes(api)),
      );
    },
    [resources],
  );
}

export const actionLabel = (action: EventAction, t: TFunction) =>
  action.type === 'platform'
    ? extractI18nObject(action.tool.label)
    : t(`workflows.steps.${action.type}`);
