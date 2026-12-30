import { useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { NodeToolbar, Position, useStore } from '@xyflow/react';
import { Copy, Play, Plus, Settings2, Trash2, Unlink } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';
import type { WorkflowStep } from '@/app/infra/entities/api';
import { STEP_META } from '../lib/catalog';
import {
  childAt,
  duplicateStep,
  isolateStep,
  removeSteps,
  startsOf,
  upstreamStarts,
} from '../lib/flow';
import { NODE_WIDTH } from '../lib/layout';
import { useCanvas, useRouteMap } from './CanvasContext';
import { useEditor } from './EditorContext';
import StepPicker from './StepPicker';

function Action({
  label,
  side,
  destructive,
  onClick,
  children,
}: {
  label: string;
  side: 'right' | 'top';
  destructive?: boolean;
  onClick?: () => void;
  children: ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label={label}
          className={cn(
            'size-7 text-muted-foreground hover:text-foreground pointer-coarse:size-9',
            destructive && 'hover:text-destructive',
          )}
          onClick={(event) => {
            event.stopPropagation();
            onClick?.();
          }}
        >
          {children}
        </Button>
      </TooltipTrigger>
      <TooltipContent side={side}>{label}</TooltipContent>
    </Tooltip>
  );
}

/** Quick actions beside the selected step. */
export default function StepActions({ step }: { step: WorkflowStep }) {
  const { t } = useTranslation();
  const {
    graph,
    setGraph,
    select,
    selected,
    readOnly,
    compact,
    resources,
    detailsOpen,
    toggleDetails,
    openTest,
  } = useEditor();
  const { addAt } = useCanvas();
  const routes = useRouteMap();
  const zoom = useStore((state) => state.transform[2]);
  const right = (step.position?.x ?? 0) + NODE_WIDTH;
  // Beside the lines that run down the side of the card.
  const lanes = Math.max(
    0,
    ...[...routes.values()]
      .map((route) => route.points[1].x - right)
      .filter((distance) => distance > 0 && distance < 56),
  );
  const [picking, setPicking] = useState(false);
  const isStart = step.type === 'start';
  const meta = STEP_META[step.type];
  const docked = compact && detailsOpen;
  const side = compact ? 'top' : 'right';
  const connected = graph.edges.some(
    (edge) => edge.from === step.id || edge.to === step.id,
  );
  const controls = (
    <div
      role="toolbar"
      aria-label={t('workflows.actions.label')}
      className={cn(
        'flex',
        docked
          ? 'items-center gap-1'
          : 'gap-0.5 rounded-(--lb-radius-button) bg-[var(--workflow-node)] p-0.5 border border-border/70 shadow-(--lb-shadow-selected-card)',
        !compact && 'flex-col',
      )}
    >
      {!readOnly && !meta?.terminal && !meta?.branching && (
        <Popover open={picking} onOpenChange={setPicking}>
          <PopoverTrigger asChild>
            <span>
              <Action
                label={t('workflows.actions.addNext')}
                side={side}
                onClick={() => setPicking(true)}
              >
                <Plus className="size-4" />
              </Action>
            </span>
          </PopoverTrigger>
          <PopoverContent
            // The list is inside the card for React: picking must not select it.
            onClick={(event) => event.stopPropagation()}
            className="w-auto p-0"
            side={compact ? 'bottom' : 'right'}
            align="start"
          >
            <StepPicker
              available={resources.availableTypes}
              allowTerminal={!childAt(graph, { from: step.id })}
              starts={upstreamStarts(graph, step.id)}
              onPick={(type, preset) => {
                setPicking(false);
                addAt({ from: step.id }, type, preset);
              }}
            />
          </PopoverContent>
        </Popover>
      )}
      <Action
        label={t('workflows.actions.test')}
        side={side}
        onClick={openTest}
      >
        <Play className="size-4" />
      </Action>
      <Action
        label={t(
          detailsOpen
            ? 'workflows.actions.hideDetails'
            : 'workflows.actions.edit',
        )}
        side={side}
        onClick={() => toggleDetails(!detailsOpen)}
      >
        <Settings2 className="size-4" />
      </Action>
      {!readOnly && !isStart && (
        <Action
          label={t('workflows.actions.duplicate')}
          side={side}
          onClick={() => {
            const copy = duplicateStep(graph, step.id, NODE_WIDTH + 56);
            if (!copy) return;
            setGraph(() => copy.graph);
            select(copy.id);
          }}
        >
          <Copy className="size-4" />
        </Action>
      )}
      {!readOnly && connected && (
        <Action
          label={t('workflows.actions.disconnect')}
          side={side}
          onClick={() => setGraph((current) => isolateStep(current, step.id))}
        >
          <Unlink className="size-4" />
        </Action>
      )}
      {!readOnly && !docked && !(isStart && startsOf(graph).length === 1) && (
        <Action
          label={t('workflows.form.deleteStep')}
          side={side}
          destructive
          onClick={() => {
            setGraph((current) => removeSteps(current, [step.id]));
            select(null);
          }}
        >
          <Trash2 className="size-4" />
        </Action>
      )}
    </div>
  );

  if (docked) {
    return (
      <div
        data-testid="step-actions"
        className="flex shrink-0 items-center justify-between gap-2 bg-muted/60 px-3 py-1"
      >
        <span className="min-w-0 truncate text-xs font-medium text-muted-foreground">
          {t('workflows.actions.label')}
        </span>
        {controls}
      </div>
    );
  }

  return (
    <NodeToolbar
      isVisible={selected === step.id}
      position={compact ? Position.Top : Position.Right}
      align={compact ? 'center' : 'start'}
      offset={compact ? 16 : 14 + lanes * zoom}
      className="nodrag nopan"
      data-testid="step-actions"
    >
      {controls}
    </NodeToolbar>
  );
}
