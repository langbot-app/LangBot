import { AssistantAction } from '../../components/assistant/AssistantAction';
import { useContext, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, CircleAlert, Forward } from 'lucide-react';
import type {
  WorkflowExecution,
  WorkflowStepRun,
} from '@/app/infra/entities/api';
import { Badge } from '@/components/ui/badge';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { cn } from '@/lib/utils';
import {
  formatDateTime,
  parseUTCTimestamp,
} from '@/app/home/monitoring/utils/dateUtils';
import { STEP_META, stepBranches } from '../lib/catalog';
import { describeError } from '../lib/issues';
import { EditorContext } from '../editor/EditorContext';
import { useFieldLabel } from '../editor/summary';
import { ValueList } from '../editor/values';
import { branchValue, useOutputLabel } from '../editor/variables';

const STATUS_STYLE: Record<string, string> = {
  completed:
    'border-emerald-200/70 bg-emerald-50/70 text-emerald-700 dark:border-emerald-800/50 dark:bg-emerald-950/30 dark:text-emerald-300',
  failed:
    'border-red-200/70 bg-red-50/70 text-red-700 dark:border-red-800/50 dark:bg-red-950/30 dark:text-red-300',
  running:
    'border-blue-200/70 bg-blue-50/70 text-blue-700 dark:border-blue-800/50 dark:bg-blue-950/30 dark:text-blue-300',
  waiting:
    'border-amber-200/70 bg-amber-50/70 text-amber-700 dark:border-amber-800/50 dark:bg-amber-950/30 dark:text-amber-300',
};

const DOT_STYLE: Record<string, string> = {
  completed: 'bg-emerald-500',
  failed: 'bg-red-500',
  running: 'bg-blue-500',
  waiting: 'bg-amber-500',
};

export function StatusDot({ status }: { status: string }) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        'inline-block size-2 shrink-0 rounded-full',
        DOT_STYLE[status] ?? 'bg-muted-foreground/40',
      )}
    />
  );
}

export function ExecutionStatusBadge({ status }: { status: string }) {
  const { t } = useTranslation();
  return (
    <Badge
      variant="outline"
      className={cn(
        'gap-1.5 whitespace-nowrap',
        STATUS_STYLE[status] ??
          'border-border bg-muted/40 text-muted-foreground',
      )}
    >
      <StatusDot status={status} />
      {t(`workflows.run.status.${status}`, { defaultValue: status })}
    </Badge>
  );
}

export function formatStartedAt(value?: string | null): string {
  if (!value) return '—';
  const date = parseUTCTimestamp(value);
  return Number.isNaN(date.getTime()) ? '—' : formatDateTime(date);
}

export function formatDuration(ms?: number | null): string {
  if (ms == null) return '—';
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
}

export function triggerLabel(trigger: string, t: (key: string) => string) {
  return t(`workflows.run.trigger.${trigger}`);
}

function StepRow({
  step,
  index,
  executionError,
}: {
  step: WorkflowStepRun;
  index: number;
  executionError?: string | null;
}) {
  const { t } = useTranslation();
  const editor = useContext(EditorContext);
  const fieldLabel = useFieldLabel();
  const outputLabel = useOutputLabel();
  const definition = editor?.graph.nodes.find(
    (node) => node.id === step.node_id,
  );
  const branch =
    step.branch &&
    ((definition &&
      stepBranches(
        definition,
        t('workflows.branches.else'),
        (i) => t('workflows.branches.unnamed', { index: i + 1 }),
        { each: t('workflows.loop.each'), done: t('workflows.loop.done') },
      )?.find((item) => item.id === step.branch)?.label) ||
      (step.branch === 'else' ? t('workflows.branches.else') : step.branch));
  const [open, setOpen] = useState(step.status === 'failed');
  const meta = STEP_META[step.node_type];
  const Icon = meta?.icon;
  const typeLabel = t(`workflows.steps.${step.node_type}`, {
    defaultValue: step.node_type,
  });
  const name =
    step.node_name && step.node_name !== step.node_id
      ? step.node_name
      : typeLabel;
  return (
    <Collapsible open={open} onOpenChange={setOpen}>
      <div className="rounded-(--lb-radius-button) overflow-hidden">
        <CollapsibleTrigger className="flex w-full items-center gap-2 px-2 py-3 text-left @md/execution:gap-3 @md/execution:px-3 transition-colors hover:bg-muted data-[state=open]:bg-muted focus-visible:outline-ring">
          <span className="hidden w-5 shrink-0 text-center @md/execution:block text-xs text-muted-foreground tabular-nums">
            {index + 1}
          </span>
          {Icon && (
            <span
              className={cn(
                'grid size-7 shrink-0 place-items-center rounded-lg',
                meta.tone,
              )}
            >
              <Icon className="size-3.5" />
            </span>
          )}
          <span className="min-w-0 flex-1">
            <span className="block break-words text-sm font-medium [overflow-wrap:anywhere]">
              {name}
            </span>
            {(branch || name !== typeLabel) && (
              <span className="block truncate text-xs text-muted-foreground">
                {name !== typeLabel ? typeLabel : ''}
                {branch ? ` → ${branch}` : ''}
              </span>
            )}
          </span>
          <span className="hidden text-xs tabular-nums text-muted-foreground @md/execution:block">
            {formatDuration(step.duration_ms)}
          </span>
          <ExecutionStatusBadge status={step.status} />
          <ChevronRight
            className={cn(
              'size-4 shrink-0 text-muted-foreground transition-transform',
              open && 'rotate-90',
            )}
          />
        </CollapsibleTrigger>
        <CollapsibleContent>
          <div className="space-y-3 px-3 py-4">
            <p className="text-xs tabular-nums text-muted-foreground @md/execution:hidden">
              {t('workflows.run.duration')} · {formatDuration(step.duration_ms)}
            </p>
            {step.error && step.error !== executionError && (
              <p className="flex items-start gap-2 rounded-lg border border-red-200/70 bg-red-50/70 p-2.5 text-xs text-red-700 dark:border-red-800/50 dark:bg-red-950/30 dark:text-red-300">
                <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
                <span className="break-all">{step.error}</span>
              </p>
            )}
            <div className="grid min-w-0 gap-3 @xl/execution:grid-cols-2">
              <ValueList
                title={t('workflows.form.runInputs')}
                values={step.inputs}
                show={(key, value) => {
                  if (typeof value === 'string') {
                    if (step.node_type === 'table' && key === 'action')
                      return t(`workflows.table.actions.${value}`, {
                        defaultValue: value,
                      });
                    if (step.node_type === 'transform' && key === 'mode')
                      return t(`workflows.transform.modes.${value}`, {
                        defaultValue: value,
                      });
                  }
                  return value;
                }}
                label={(key) =>
                  definition ? fieldLabel(definition, key) : key
                }
              />
              <ValueList
                title={t('workflows.form.runOutputs')}
                values={step.outputs}
                show={(key, value) => branchValue(definition, key, value, t)}
                label={outputLabel}
              />
            </div>
          </div>
        </CollapsibleContent>
      </div>
    </Collapsible>
  );
}

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="text-sm font-medium tabular-nums [overflow-wrap:anywhere]">
        {value}
      </p>
    </div>
  );
}

export function ExecutionDetail({
  execution,
}: {
  execution: WorkflowExecution;
}) {
  const { t } = useTranslation();
  const editor = useContext(EditorContext);
  const steps = execution.steps ?? [];
  return (
    <div
      className="@container/execution space-y-4"
      data-testid="workflow-execution-detail"
    >
      <div className="flex flex-wrap items-center gap-x-5 gap-y-3 rounded-(--lb-radius-card) bg-muted p-3 @md/execution:p-4">
        <ExecutionStatusBadge status={execution.status} />
        {execution.status === 'failed' && (
          <AssistantAction task="diagnose" reference={execution.uuid} />
        )}
        <Fact
          label={t('workflows.run.startedAt')}
          value={formatStartedAt(execution.started_at)}
        />
        <Fact
          label={t('workflows.run.duration')}
          value={formatDuration(execution.duration_ms)}
        />
        <Fact
          label={t('workflows.run.triggerLabel')}
          value={triggerLabel(execution.trigger, t)}
        />
        {execution.input_text && (
          <Fact label={t('workflows.run.input')} value={execution.input_text} />
        )}
      </div>
      {execution.error && (
        <p className="flex items-start gap-2 rounded-xl border border-red-200/70 bg-red-50/70 p-3 text-sm text-red-700 dark:border-red-800/50 dark:bg-red-950/30 dark:text-red-300">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span className="break-all">
            {editor
              ? describeError(execution.error, editor.graph, t)
              : execution.error}
          </span>
        </p>
      )}
      {execution.handoff && (
        <p className="flex items-center gap-2 rounded-xl border border-amber-200/70 bg-amber-50/70 p-3 text-sm text-amber-800 dark:border-amber-800/50 dark:bg-amber-950/30 dark:text-amber-300">
          <Forward className="size-4 shrink-0" />
          {t('workflows.test.handoff', {
            name: execution.handoff.name ?? execution.handoff.target_uuid,
          })}
        </p>
      )}
      <div className="space-y-2">
        <p className="text-sm font-medium">
          {t('workflows.run.steps', { count: steps.length })}
        </p>
        {steps.map((step, index) => (
          <StepRow
            key={`${step.node_id}-${step.seq}`}
            step={step}
            index={index}
            executionError={execution.error}
          />
        ))}
      </div>
    </div>
  );
}
