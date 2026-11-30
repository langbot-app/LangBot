import { useTranslation } from 'react-i18next';
import { ChevronRight, ListChecks } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { cn } from '@/lib/utils';
import { STEP_META } from '@/app/home/workflows/lib/catalog';
import { triggerTitle } from '@/app/home/workflows/editor/summary';
import { useOutputLabel } from '@/app/home/workflows/editor/variables';
import { parseTemplate } from '@/app/home/workflows/lib/template';
import { extractI18nObject } from '@/i18n/I18nProvider';
import type { I18nObject } from '@/app/infra/entities/common';
import type { WorkflowStepType } from '@/app/infra/entities/api';

interface PreviewStep {
  id: string;
  type: WorkflowStepType;
  name: string;
  trigger?: string | null;
  events?: string[];
  action?: I18nObject | null;
  detail?: string;
  depth: number;
  branch?: string | null;
  change: 'added' | 'changed' | 'kept' | 'removed';
}

export interface WorkflowPreviewData {
  name: string;
  updates: boolean;
  is_enabled: boolean;
  operations: string[];
  steps: PreviewStep[];
}

const CHANGE: Record<PreviewStep['change'], string> = {
  added:
    'border-emerald-300 text-emerald-700 dark:border-emerald-400/40 dark:text-emerald-300',
  changed:
    'border-amber-300 text-amber-700 dark:border-amber-400/40 dark:text-amber-300',
  removed: 'border-destructive/40 text-destructive',
  kept: '',
};

/** A step's detail in words: names instead of ids, as on the canvas. */
function usePreviewText(steps: PreviewStep[]) {
  const { t } = useTranslation();
  const outputLabel = useOutputLabel();
  const title = (step: PreviewStep) => {
    if (step.name) return step.name;
    if (step.type !== 'start') return t(`workflows.steps.${step.type}`);
    return step.events?.length
      ? triggerTitle({ type: 'event', events: step.events }, t)
      : t(`workflows.triggers.kinds.${step.trigger ?? 'message'}`);
  };
  const reference = (path: string) => {
    const [head, ...rest] = path.split('.');
    if (head === 'memory') return outputLabel(path);
    const source = steps.find((step) => step.id === head);
    const value = outputLabel(rest.join('.'));
    return source ? `${title(source)} · ${value}` : value;
  };
  const detail = (step: PreviewStep) => {
    const raw = step.detail ?? '';
    const text = plainReferences(
      step.type === 'send'
        ? raw.replace(/^(group|person) /, (_, kind: string) => {
            return `${t(`workflows.send.${kind}`)} `;
          })
        : raw,
      reference,
    );
    const lead: string[] = [];
    if (step.events?.length && step.name)
      lead.push(triggerTitle({ type: 'event', events: step.events }, t));
    if (step.action) lead.push(extractI18nObject(step.action));
    return [...lead, text].filter(Boolean).join(' ');
  };
  return { title, detail };
}

const plainReferences = (text: string, label: (path: string) => string) =>
  parseTemplate(text)
    .map((part) =>
      part.kind === 'text' ? part.text : `「${label(part.path)}」`,
    )
    .join('');

/** What a workflow will do, step by step, before it is confirmed. */
export function WorkflowPreview({
  data,
  onCanvas = false,
}: {
  data: WorkflowPreviewData;
  /** The open editor shows the steps already. */
  onCanvas?: boolean;
}) {
  const { t } = useTranslation();
  const { title, detail } = usePreviewText(data.steps);
  return (
    <div className="space-y-2" data-testid="assistant-workflow-preview">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-sm font-semibold break-words">{data.name}</span>
        <Badge variant="secondary" className="font-normal">
          {t(
            data.updates
              ? data.is_enabled
                ? 'assistant.workflow.updatesLive'
                : 'assistant.workflow.updates'
              : 'assistant.workflow.creates',
          )}
        </Badge>
      </div>
      <Collapsible defaultOpen={!onCanvas} className="group/list space-y-1">
        {onCanvas && (
          <CollapsibleTrigger asChild>
            <Button
              variant="ghost"
              size="sm"
              className="-ml-1.5 h-7 gap-1.5 px-1.5 text-xs font-normal text-muted-foreground has-[>svg]:px-1.5"
            >
              <ListChecks className="size-3.5" />
              {t('assistant.workflow.onCanvas', { count: data.steps.length })}
              <ChevronRight className="size-3.5 transition-transform group-data-[state=open]/list:rotate-90" />
            </Button>
          </CollapsibleTrigger>
        )}
        <CollapsibleContent>
          <ol className="max-h-80 space-y-1 overflow-y-auto pr-1">
            {data.steps.map((step) => {
              const meta = STEP_META[step.type];
              const Icon = meta?.icon;
              return (
                <li
                  key={step.id}
                  style={{ marginLeft: `${step.depth * 14}px` }}
                  className={cn(
                    'flex items-start gap-2 rounded-md border bg-background p-1.5',
                    step.change === 'kept' && data.updates && 'opacity-60',
                  )}
                >
                  {Icon && (
                    <span
                      className={cn(
                        'grid size-6 shrink-0 place-items-center rounded-md',
                        meta.tone,
                      )}
                    >
                      <Icon className="size-3.5" />
                    </span>
                  )}
                  <div className="min-w-0 flex-1">
                    <p className="flex flex-wrap items-center gap-1 text-xs font-medium">
                      {step.branch && (
                        <Badge
                          variant="outline"
                          className="max-w-full truncate rounded-full px-1.5 py-0 text-[11px] font-normal"
                        >
                          {step.branch === 'else'
                            ? t('workflows.branches.else')
                            : step.branch}
                        </Badge>
                      )}
                      <span className="min-w-0 break-words">{title(step)}</span>
                      {data.updates && step.change !== 'kept' && (
                        <Badge
                          variant="outline"
                          className={cn(
                            'px-1.5 py-0 text-[11px] font-normal',
                            CHANGE[step.change],
                          )}
                        >
                          {t(`assistant.workflow.${step.change}`)}
                        </Badge>
                      )}
                    </p>
                    {detail(step) && (
                      <p className="max-h-24 overflow-y-auto text-xs break-words whitespace-pre-wrap text-muted-foreground">
                        {detail(step)}
                      </p>
                    )}
                  </div>
                </li>
              );
            })}
          </ol>
        </CollapsibleContent>
      </Collapsible>
      {data.operations.length > 0 && (
        <p className="text-xs break-words text-amber-700 dark:text-amber-300">
          {t('assistant.workflow.operations', {
            names: data.operations.join(', '),
          })}
        </p>
      )}
    </div>
  );
}

/** Every argument of a call; what is confirmed must be visible. */
export function CallArguments({ args }: { args: unknown }) {
  const { t, i18n } = useTranslation();
  if (!args || typeof args !== 'object' || Array.isArray(args)) return null;
  const entries = Object.entries(args as Record<string, unknown>).filter(
    ([key, value]) => key !== 'operation_id' && value !== undefined,
  );
  if (!entries.length) return null;
  const label = (key: string) =>
    i18n.exists(`assistant.args.${key}`)
      ? t(`assistant.args.${key}`)
      : key.replace(/_/g, ' ');
  const text = (value: unknown) => {
    if (typeof value === 'boolean')
      return t(value ? 'workflows.types.yes' : 'workflows.types.no');
    if (value === null || value === '') return t('assistant.args._empty');
    return typeof value === 'object'
      ? JSON.stringify(value, null, 2)
      : String(value);
  };
  return (
    <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 gap-y-1 rounded-md border border-border/50 bg-background/80 p-2.5 text-xs">
      {entries.map(([key, value]) => (
        <div key={key} className="contents">
          <dt className="shrink-0 font-medium text-muted-foreground">
            {label(key)}
          </dt>
          <dd className="max-h-48 overflow-y-auto break-all whitespace-pre-wrap text-foreground">
            {text(value)}
          </dd>
        </div>
      ))}
    </dl>
  );
}
