import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, CircleAlert, ListTree, Plus } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { cn } from '@/lib/utils';
import type { WorkflowTrigger } from '@/app/infra/entities/api';
import { STEP_META } from '../lib/catalog';
import { addStarts, startsOf, triggerOf } from '../lib/flow';
import { startColor } from '../lib/ports';
import { useEditor } from './EditorContext';
import EventDialog from './EventDialog';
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
  const [indexOpen, setIndexOpen] = useState(false);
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
      role="group"
      aria-label={t('workflows.starts.handles')}
      className="flex min-w-0 flex-1 items-start justify-between gap-2"
    >
      <div
        className="pointer-events-auto flex min-w-0 items-center gap-1 rounded-(--lb-radius-card) border border-border/70 bg-card p-1 text-sm shadow-(--lb-shadow-selected-card)"

        data-testid="start-bar"
      >
        <div className="flex min-w-0 items-center gap-1 overflow-x-auto [scrollbar-width:none]">
          {starts.map((step) => {
            const Icon = startIcon(step);
            const color = startColor(graph, step.id);
            const broken = issues.some(
              (issue) =>
                issue.node_id === step.id && issue.severity === 'error',
            );
            return (
              <Button
                key={step.id}
                type="button"
                variant="ghost"
                size="sm"
                data-testid={`start-chip-${step.id}`}
                className={cn(
                  'h-8 shrink-0 gap-1.5 rounded-(--lb-radius-button) px-3 text-sm font-medium @max-3xl/editor:h-9',
                  selected === step.id &&
                    'bg-(--lb-selection) text-(--lb-link)',
                  broken && 'text-destructive',
                )}
                onClick={() => onFocus(step.id)}
              >
                <Icon className="size-3.5" style={{ color }} />
                <span className="max-w-48 truncate">{title(step)}</span>
              </Button>
            );
          })}
        </div>
        {!readOnly && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-8 shrink-0 gap-1 rounded-(--lb-radius-button) px-2 text-sm text-muted-foreground @max-3xl/editor:h-9"
                title={t('workflows.starts.add')}
                aria-label={t('workflows.starts.add')}
                data-testid="add-start"
              >
                <Plus className="size-3.5" />
                <span
                  className={
                    starts.length > 1 || graph.nodes.length > 2
                      ? '@max-md/canvas:sr-only'
                      : ''
                  }
                >
                  {t('workflows.starts.add')}
                </span>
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
      </div>
      {graph.nodes.length > 2 && (
        <DropdownMenu open={indexOpen} onOpenChange={setIndexOpen}>
          <DropdownMenuTrigger asChild>
            <Button
              data-testid="workflow-step-index"
              type="button"
              variant="outline"
              className="pointer-events-auto h-[42px] shrink-0 gap-2 rounded-(--lb-radius-card) border-border/70 bg-card px-3 text-sm shadow-(--lb-shadow-selected-card) dark:bg-card @max-3xl/editor:h-[46px]"
            >
              <ListTree className="size-4 text-muted-foreground" />
              {t('workflows.market.steps', { count: graph.nodes.length })}
              <ChevronDown className="size-3.5 text-muted-foreground @max-xs/canvas:hidden" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            className="max-h-[min(65dvh,var(--radix-dropdown-menu-content-available-height))] w-[min(20rem,calc(100vw-2rem))] overflow-y-auto"
          >
            {indexOpen &&
              graph.nodes.map((step) => {
                const meta = STEP_META[step.type];
                const Icon =
                  step.type === 'start'
                    ? startIcon(step)
                    : (meta?.icon ?? CircleAlert);
                const broken = issues.some(
                  (issue) =>
                    issue.node_id === step.id && issue.severity === 'error',
                );
                return (
                  <DropdownMenuItem
                    key={step.id}
                    data-testid={`workflow-jump-${step.id}`}
                    onSelect={() => onFocus(step.id)}
                    className={cn(
                      'gap-2.5 px-2.5 py-2',
                      selected === step.id &&
                        'bg-(--lb-selection) text-(--lb-link)',
                    )}
                  >
                    <span
                      className={cn(
                        'grid size-8 shrink-0 place-items-center rounded-lg',
                        meta?.tone,
                      )}
                    >
                      <Icon className="size-4" />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block break-words font-medium [overflow-wrap:anywhere]">
                        {title(step)}
                      </span>
                      {step.name &&
                        step.name !== t(`workflows.steps.${step.type}`) && (
                          <span className="block text-xs text-muted-foreground">
                            {t(`workflows.steps.${step.type}`)}
                          </span>
                        )}
                    </span>
                    {broken && (
                      <CircleAlert
                        className="size-4 text-destructive"
                        aria-label={t('workflows.issueCountHint')}
                      />
                    )}
                  </DropdownMenuItem>
                );
              })}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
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
