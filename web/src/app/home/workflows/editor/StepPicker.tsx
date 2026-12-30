import { useState } from 'react';
import { Button } from '@/components/ui/button';
import { useTranslation } from 'react-i18next';
import { Search } from 'lucide-react';
import { ClearableInput } from '@/components/ui/clearable-input';
import { useIsMobile } from '@/hooks/use-mobile';
import { cn } from '@/lib/utils';
import type { WorkflowStep, WorkflowStepType } from '@/app/infra/entities/api';
import {
  EDITABLE_TYPES,
  PICKER_ORDER,
  STEP_META,
  type StepCategory,
} from '../lib/catalog';
import { actionLabel, useEventActions } from './useEventActions';

const CATEGORIES: StepCategory[] = ['ai', 'logic', 'action'];

export default function StepPicker({
  available,
  allowTerminal,
  starts,
  onPick,
}: {
  available: Set<string> | null;
  allowTerminal: boolean;
  /** Starts leading here; what their events offer comes first. */
  starts: WorkflowStep[];
  onPick: (
    type: WorkflowStepType,
    preset?: { name: string; config: Record<string, unknown> },
  ) => void;
}) {
  const { t } = useTranslation();
  const mobile = useIsMobile();
  const [query, setQuery] = useState('');
  const needle = query.trim().toLowerCase();
  const types = PICKER_ORDER.filter(
    (type) =>
      EDITABLE_TYPES.has(type) &&
      (!available || available.has(type)) &&
      (allowTerminal || !STEP_META[type].terminal) &&
      (!needle ||
        t(`workflows.steps.${type}`).toLowerCase().includes(needle) ||
        t(`workflows.stepDesc.${type}`).toLowerCase().includes(needle)),
  );
  const actions = useEventActions()(starts).filter(
    (action) =>
      // Replying and asking are steps below already.
      action.type === 'platform' &&
      (!available || available.has('platform')) &&
      (!needle ||
        actionLabel(action, t).toLowerCase().includes(needle) ||
        action.tool.name.includes(needle)),
  );
  return (
    <div
      className="max-h-[min(70dvh,var(--radix-popover-content-available-height))] w-[min(460px,calc(100vw-2rem))] overflow-y-auto overscroll-contain px-2 pb-2 text-sm"
      data-testid="step-picker"
    >
      <div className="sticky top-0 z-10 -mx-1 bg-popover px-1 pt-2 pb-1">
        <Search className="pointer-events-none absolute top-5 left-4 z-10 size-4 text-muted-foreground" />
        <ClearableInput
          // On a phone the keyboard would cover the list.
          autoFocus={!mobile}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder={t('workflows.picker.search')}
          inputClassName="pl-9"
          aria-label={t('workflows.picker.search')}
        />
      </div>
      {actions.length > 0 && (
        <div data-testid="picker-event">
          <p className="px-2 pt-3 pb-1.5 text-xs font-medium text-muted-foreground">
            {t('workflows.eventActions.title')}
          </p>
          <div className="flex flex-wrap gap-1.5 px-2 pb-1">
            {actions.map((action) => {
              const Icon = STEP_META.platform.icon;
              const label = actionLabel(action, t);
              return (
                <Button
                  key={action.tool.name}
                  type="button"
                  variant="outline"
                  size="sm"
                  data-testid={`pick-${action.tool.name}`}
                  title={
                    action.unsupported
                      ? t('workflows.platform.unsupported')
                      : undefined
                  }
                  className={cn(
                    'h-auto min-h-8 gap-1.5 px-2.5 py-1.5 text-left text-xs font-normal whitespace-normal [overflow-wrap:anywhere]',
                    action.unsupported && 'text-muted-foreground opacity-60',
                  )}
                  onClick={() =>
                    onPick(action.type, { name: label, config: action.config })
                  }
                >
                  <Icon className="size-3.5" />
                  {label}
                </Button>
              );
            })}
          </div>
        </div>
      )}
      {CATEGORIES.map((category) => {
        const items = types.filter(
          (type) => STEP_META[type].category === category,
        );
        if (!items.length) return null;
        return (
          <div key={category}>
            <p className="px-2 pt-3 pb-1.5 text-xs font-medium text-muted-foreground">
              {t(`workflows.picker.${category}`)}
            </p>
            <div className="grid gap-0.5 sm:grid-cols-2">
              {items.map((type) => {
                const meta = STEP_META[type];
                const Icon = meta.icon;
                return (
                  <Button
                    key={type}
                    type="button"
                    variant="ghost"
                    data-testid={`pick-${type}`}
                    className="h-auto min-w-0 items-start justify-start gap-2.5 rounded-(--lb-radius-button) p-2 text-left font-normal whitespace-normal [overflow-wrap:anywhere]"
                    onClick={() => onPick(type)}
                  >
                    <span
                      className={cn(
                        'grid size-8 shrink-0 place-items-center rounded-lg',
                        meta.tone,
                      )}
                    >
                      <Icon className="size-4" />
                    </span>
                    <span className="min-w-0">
                      <span className="block font-medium leading-5">
                        {t(`workflows.steps.${type}`)}
                      </span>
                      <span className="block text-xs leading-4 text-muted-foreground">
                        {t(`workflows.stepDesc.${type}`)}
                      </span>
                    </span>
                  </Button>
                );
              })}
            </div>
          </div>
        );
      })}
      {!types.length && !actions.length && (
        <p className="p-3 text-center text-muted-foreground">
          {t('workflows.picker.empty')}
        </p>
      )}
    </div>
  );
}
