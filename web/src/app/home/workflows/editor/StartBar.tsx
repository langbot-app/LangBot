import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { cn } from '@/lib/utils';
import type { WorkflowTrigger } from '@/app/infra/entities/api';
import { addStarts, startsOf, triggerOf } from '../lib/flow';
import { startColor } from '../lib/ports';
import { useEditor } from './EditorContext';
import EventDialog from './EventDialog';
import ActivitySettings from './ActivitySettings';
import { startIcon, TRIGGER_ICONS, useStepTitle } from './summary';

type Kind = WorkflowTrigger['type'];

/** What this workflow handles: one chip per start on the canvas. */
export default function StartBar({
  onFocus,
}: {
  onFocus: (ids: string | string[]) => void;
}) {
  const { t } = useTranslation();
  const { graph, setGraph, selected, issues, readOnly, timezone, setTimezone } =
    useEditor();
  const title = useStepTitle();
  const [events, setEvents] = useState(false);
  const starts = startsOf(graph);
  const add = (triggers: WorkflowTrigger[]) => {
    const result = addStarts(graph, triggers);
    setGraph(() => result.graph);
    if (result.ids.length) onFocus(result.ids);
  };
  const pick = (kind: Kind) => {
    if (kind === 'event') {
      setEvents(true);
      return;
    }
    if (kind === 'schedule' && timezone === 'UTC')
      setTimezone(Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC');
    const defaults: Record<Exclude<Kind, 'event'>, WorkflowTrigger> = {
      message: { type: 'message' },
      command: {
        type: 'command',
        name: '',
        aliases: [],
        args: [],
        bots: 'all',
      },
      schedule: {
        type: 'schedule',
        cron: '0 8 * * *',
        bot_uuid: '',
        targets: [{ type: 'group', id: '' }],
      },
      webhook: { type: 'webhook', bot_uuid: '' },
    };
    add([defaults[kind]]);
  };
  const hasMessage = starts.some((step) => triggerOf(step).type === 'message');
  const kinds = (
    ['message', 'event', 'command', 'schedule', 'webhook'] as Kind[]
  ).filter((kind) => kind !== 'message' || !hasMessage);
  return (
    <div
      className="flex min-h-11 shrink-0 items-center gap-1.5 overflow-x-auto border-b px-3 py-1.5 text-xs [scrollbar-width:none] @3xl/editor:flex-wrap"
      data-testid="start-bar"
    >
      <span className="mr-1 shrink-0 text-muted-foreground @max-3xl/editor:hidden">
        {t('workflows.starts.handles')}
      </span>
      {starts.map((step) => {
        const Icon = startIcon(step);
        const color = startColor(graph, step.id);
        const broken = issues.some(
          (issue) => issue.node_id === step.id && issue.severity === 'error',
        );
        return (
          <Button
            key={step.id}
            type="button"
            variant="outline"
            size="sm"
            data-testid={`start-chip-${step.id}`}
            className={cn(
              'h-7 shrink-0 gap-1.5 rounded-full px-2.5 text-xs font-normal @max-3xl/editor:h-8',
              selected === step.id && 'border-primary',
              broken && 'border-destructive/60 text-destructive',
            )}
            onClick={() => onFocus(step.id)}
          >
            <Icon className="size-3.5" style={{ color }} />
            <span className="max-w-48 truncate">{title(step)}</span>
          </Button>
        );
      })}
      {!readOnly && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 shrink-0 gap-1 rounded-full px-2.5 text-xs @max-3xl/editor:h-8"
              data-testid="add-start"
            >
              <Plus className="size-3.5" />
              {t('workflows.starts.add')}
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" className="w-72">
            {kinds.map((kind) => {
              const Icon = TRIGGER_ICONS[kind];
              return (
                <DropdownMenuItem
                  key={kind}
                  onClick={() => pick(kind)}
                  className="items-start gap-2.5 py-2"
                >
                  <Icon className="mt-0.5 size-4" />
                  <span>
                    <span className="block text-sm">
                      {t(`workflows.triggers.kinds.${kind}`)}
                    </span>
                    <span className="block text-xs text-muted-foreground">
                      {t(`workflows.triggers.descriptions.${kind}`)}
                    </span>
                  </span>
                </DropdownMenuItem>
              );
            })}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
      <ActivitySettings />
      {events && (
        <EventDialog
          used={starts.flatMap((step) => {
            const trigger = triggerOf(step);
            return trigger.type === 'event'
              ? ((trigger.events as string[]) ?? [])
              : [];
          })}
          onClose={() => setEvents(false)}
          onAdd={(picked) => {
            setEvents(false);
            add(picked.map((event) => ({ type: 'event', events: [event] })));
          }}
        />
      )}
    </div>
  );
}
