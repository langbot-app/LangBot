import { memo, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Handle,
  Position,
  useUpdateNodeInternals,
  type NodeProps,
} from '@xyflow/react';
import {
  ChevronDown,
  CircleAlert,
  CircleCheck,
  CircleX,
  LoaderCircle,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';
import { STEP_META, stepBranches } from '../lib/catalog';
import { childAt, stepById } from '../lib/flow';
import { netOf } from '../lib/nets';
import { NODE_WIDTH } from '../lib/layout';
import { inputFields, readField, visibleOutputs } from '../lib/ports';
import { outputInfo } from '../lib/types';
import AddStepButton from './AddStepButton';
import { useCanvas } from './CanvasContext';
import { useEditor } from './EditorContext';
import { paramText } from './params';
import StepActions from './StepActions';
import {
  conditionText,
  plainTemplate,
  startIcon,
  stepSummary,
  useFieldLabel,
  useStepTitle,
} from './summary';
import { TypeIcon } from './values';
import {
  branchValue,
  formatSample,
  sampleOf,
  useOutputLabel,
  useRefLabel,
} from './variables';

const FLOW_HANDLE =
  '!size-3 !rounded-full !border-2 !border-muted-foreground/60 !bg-background hover:!border-primary after:absolute after:-inset-2.5';
// The padding around the dot makes it reachable by finger.
const PORT =
  '!size-2.5 !rounded-full !border-2 !bg-background after:absolute after:-inset-1.5';

function FlowNodeView({ id }: NodeProps) {
  const { t } = useTranslation();
  const { graph, issues, lastRun, resources, selected, readOnly, preview } =
    useEditor();
  const { links, colorOf, focused, netColor, trace } = useCanvas();
  const [expanded, setExpanded] = useState(false);
  const refresh = useUpdateNodeInternals();
  const refLabel = useRefLabel(id);
  const outputLabel = useOutputLabel();
  const fieldLabel = useFieldLabel();
  const title = useStepTitle();
  const step = stepById(graph, id);

  const outputs = step
    ? visibleOutputs(graph, step, expanded, links)
    : { keys: [], hidden: 0 };
  const fields = step ? inputFields(step) : [];
  const branches = step
    ? stepBranches(
        step,
        t('workflows.branches.else'),
        (index) => t('workflows.branches.unnamed', { index: index + 1 }),
        { each: t('workflows.loop.each'), done: t('workflows.loop.done') },
      )
    : null;
  // Handles moved: React Flow must measure them again.
  const signature = JSON.stringify([outputs.keys, fields, branches]);
  useEffect(() => refresh(id), [id, refresh, signature]);

  if (!step) return null;
  const meta = STEP_META[step.type];
  const isStart = step.type === 'start';
  const Icon = isStart ? startIcon(step) : (meta?.icon ?? CircleAlert);
  const run = lastRun[id];
  const hasRun = Object.keys(lastRun).length > 0;
  const color = colorOf(id);
  const errors = issues.filter(
    (issue) => issue.node_id === id && issue.severity === 'error',
  );
  const warnings = issues.filter(
    (issue) => issue.node_id === id && issue.severity === 'warning',
  );
  const notes = errors.length ? errors : warnings;
  const branchName = (branch: string) =>
    branches?.find((item) => item.id === branch)?.label ?? branch;
  const summary =
    run && run.status !== 'failed'
      ? t('workflows.canvas.ran', { duration: run.duration_ms ?? 0 }) +
        (run.branch ? ` · → ${branchName(run.branch)}` : '')
      : stepSummary(step, t, resources, refLabel);
  /** Variables coming into a field. */
  const incoming = (field: string) => [
    ...new Set(
      links
        .filter((link) => link.target === id && link.field === field)
        .map(netOf),
    ),
  ];
  const highlighted =
    focused !== null &&
    links.some(
      (link) =>
        (link.source === focused && link.target === id) ||
        (link.target === focused && link.source === id),
    );

  return (
    <>
      {selected === id && <StepActions step={step} />}
      <Card
        data-testid={`step-${id}`}
        style={{
          width: NODE_WIDTH,
          ...(isStart ? { borderColor: color, borderTopWidth: 3 } : {}),
        }}
        className={cn(
          'group/node relative gap-0 rounded-xl border-[color:var(--workflow-node-border)] bg-[var(--workflow-node)] py-0 text-left shadow-sm transition-shadow hover:shadow-md dark:shadow-md dark:shadow-black/40',
          selected === id &&
            'border-primary ring-2 ring-primary/25 dark:ring-primary/50',
          highlighted && 'ring-1 ring-violet-400/50',
          preview &&
            'animate-in fade-in zoom-in-95 duration-300 motion-reduce:animate-none',
          preview?.changed.has(id) && 'border-[#2288ee]/60',
          preview?.writing === id &&
            'border-dashed border-[#2288ee] ring-2 ring-[#2288ee]/20',
          errors.length > 0 && 'border-destructive/60',
          run?.status === 'completed' && 'border-emerald-400',
          run?.status === 'failed' && 'border-destructive',
          hasRun && !run && 'opacity-55',
        )}
      >
        {!isStart && (
          <Handle
            type="target"
            id="flow"
            position={Position.Top}
            className={FLOW_HANDLE}
            isConnectable={!readOnly}
          />
        )}
        <div className="flex items-center gap-2.5 px-3 py-2.5">
          <span
            className={cn(
              'grid size-8 shrink-0 place-items-center rounded-lg',
              !isStart && meta?.tone,
            )}
            style={
              isStart ? { color, backgroundColor: `${color}1f` } : undefined
            }
          >
            <Icon className="size-4" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-medium">
              {title(step)}
            </span>
            <span className="block truncate text-xs text-muted-foreground">
              {summary}
            </span>
          </span>
          {preview?.writing === id && (
            <LoaderCircle className="size-4 shrink-0 animate-spin text-[#2288ee] motion-reduce:animate-none" />
          )}
          {run?.status === 'completed' && (
            <CircleCheck className="size-4 shrink-0 text-emerald-500" />
          )}
          {run?.status === 'failed' && (
            <CircleX className="size-4 shrink-0 text-destructive" />
          )}
          {!run && notes.length > 0 && (
            <Tooltip>
              <TooltipTrigger asChild>
                <CircleAlert
                  className={cn(
                    'size-4 shrink-0',
                    errors.length ? 'text-destructive' : 'text-amber-500',
                  )}
                  data-testid={`issue-${id}`}
                />
              </TooltipTrigger>
              <TooltipContent side="right" className="max-w-64">
                {[
                  ...new Set(
                    notes.map((issue) =>
                      t(`workflows.issues.${issue.code}`, {
                        defaultValue: issue.code,
                      }),
                    ),
                  ),
                ].map((text) => (
                  <p key={text}>{text}</p>
                ))}
              </TooltipContent>
            </Tooltip>
          )}
        </div>
        {(fields.length > 0 || outputs.keys.length > 0) && (
          <div className="border-t border-[color:var(--workflow-node-border)] py-1 text-xs">
            {fields.map((field) => {
              const value = readField(step.config, field);
              const nets = incoming(field);
              return (
                <div
                  key={field}
                  className="relative flex h-6 items-center gap-2 px-3"
                  data-testid={`in-${id}-${field}`}
                  onMouseEnter={() => nets.length === 1 && trace(nets[0])}
                  onMouseLeave={() => trace(null)}
                >
                  <Handle
                    type="target"
                    id={`in:${field}`}
                    position={Position.Left}
                    isConnectable={!readOnly}
                    className={PORT}
                    style={{
                      borderColor:
                        nets.length === 1
                          ? netColor(nets[0])
                          : nets.length
                            ? 'var(--foreground)'
                            : 'var(--muted-foreground)',
                    }}
                  />
                  <span className="max-w-[45%] shrink-0 truncate">
                    {fieldLabel(step, field)}
                  </span>
                  {nets.length > 0 && (
                    <span
                      className="flex max-w-[35%] shrink-0 gap-0.5 overflow-hidden"
                      title={`${nets.length} connected data paths`}
                    >
                      {nets.map((item) => (
                        <span
                          key={item}
                          className="size-1.5 shrink-0 rounded-full"
                          style={{ backgroundColor: netColor(item) }}
                        />
                      ))}
                    </span>
                  )}
                  <span className="min-w-0 flex-1 truncate text-right text-muted-foreground">
                    {(/\.left$/.test(field)
                      ? conditionText(step, field, t, refLabel)
                      : (paramText(field, value, resources, t) ??
                        plainTemplate(value, refLabel))) || '—'}
                  </span>
                </div>
              );
            })}
            {outputs.keys.map((key) => {
              const net = netOf({ source: id, key });
              const lineColor = netColor(net);
              const sample = formatSample(
                branchValue(step, key, sampleOf(run?.outputs, step, key), t),
                t,
              );
              return (
                <div
                  key={key}
                  className="relative flex h-6 items-center justify-end gap-2 px-3"
                  data-testid={`out-${id}-${key}`}
                  onMouseEnter={() => lineColor && trace(net)}
                  onMouseLeave={() => trace(null)}
                >
                  <span className="min-w-0 flex-1 truncate text-muted-foreground">
                    {sample || t('workflows.canvas.output')}
                  </span>
                  <span className="max-w-[70%] shrink-0 truncate">
                    {outputLabel(key)}
                  </span>
                  <TypeIcon type={outputInfo(graph, step, key).type} />
                  <Handle
                    type="source"
                    id={`out:${key}`}
                    position={Position.Right}
                    isConnectable={!readOnly}
                    className={PORT}
                    style={{
                      borderColor: lineColor ?? 'var(--muted-foreground)',
                      backgroundColor: lineColor ?? 'var(--background)',
                    }}
                  />
                </div>
              );
            })}
            {(outputs.hidden > 0 || expanded) && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="nodrag h-6 w-full justify-end gap-1 rounded-none px-3 text-xs font-normal text-muted-foreground"
                onClick={(event) => {
                  event.stopPropagation();
                  setExpanded(!expanded);
                }}
              >
                {expanded
                  ? t('workflows.canvas.lessOutputs')
                  : t('workflows.canvas.moreOutputs', {
                      count: outputs.hidden,
                    })}
                <ChevronDown
                  className={cn('size-3', expanded && 'rotate-180')}
                />
              </Button>
            )}
          </div>
        )}
        {branches ? (
          <div className="flex items-center justify-around gap-1 border-t border-[color:var(--workflow-node-border)] px-2 pt-1.5 pb-2.5">
            {branches.map((branch) => {
              const free = !childAt(graph, { from: id, branch: branch.id });
              return (
                <div
                  key={branch.id}
                  className="relative flex min-w-0 flex-1 justify-center"
                >
                  <Badge
                    variant="outline"
                    className={cn(
                      'block max-w-full truncate rounded-full font-normal',
                      branch.isElse
                        ? 'bg-muted text-muted-foreground'
                        : 'border-violet-200 bg-violet-50 text-violet-700 dark:border-violet-400/30 dark:bg-violet-400/15 dark:text-violet-200',
                      run?.branch === branch.id && 'border-emerald-400',
                    )}
                  >
                    {branch.label}
                  </Badge>
                  <Handle
                    type="source"
                    id={`flow:${branch.id}`}
                    position={Position.Bottom}
                    isConnectable={!readOnly}
                    className={FLOW_HANDLE}
                    style={{ bottom: -10 }}
                  />
                  {free && (
                    <AddStepButton
                      slot={{ from: id, branch: branch.id }}
                      className="absolute top-full left-1/2 mt-5 -translate-x-1/2"
                    />
                  )}
                </div>
              );
            })}
          </div>
        ) : (
          !meta?.terminal && (
            <>
              <Handle
                type="source"
                id="flow"
                position={Position.Bottom}
                isConnectable={!readOnly}
                className={FLOW_HANDLE}
              />
              {!childAt(graph, { from: id }) && (
                <AddStepButton
                  slot={{ from: id }}
                  className="absolute top-full left-1/2 mt-3 -translate-x-1/2"
                />
              )}
            </>
          )
        )}
      </Card>
    </>
  );
}

export default memo(FlowNodeView);
