import { useTranslation } from 'react-i18next';
import {
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  useInternalNode,
  type EdgeProps,
} from '@xyflow/react';
import { X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import type { Slot } from '../lib/flow';
import type { DataLink } from '../lib/ports';
import { gutterRoute, roundedPath } from '../lib/route';
import AddStepButton from './AddStepButton';
import { useCanvas, useCards } from './CanvasContext';
import { useEditor } from './EditorContext';

function EdgeTools({
  x,
  y,
  visible,
  children,
}: {
  x: number;
  y: number;
  visible: boolean;
  children: React.ReactNode;
}) {
  return (
    <EdgeLabelRenderer>
      <div
        className={cn(
          'nodrag nopan absolute flex gap-1 transition-opacity',
          visible
            ? 'pointer-events-auto opacity-100'
            : 'pointer-events-none opacity-0',
        )}
        style={{
          transform: `translate(-50%, -50%) translate(${x}px, ${y}px)`,
          zIndex: 5,
        }}
      >
        {children}
      </div>
    </EdgeLabelRenderer>
  );
}

function RemoveButton({
  label,
  onClick,
}: {
  label: string;
  onClick: () => void;
}) {
  return (
    <Button
      type="button"
      variant="outline"
      size="icon"
      aria-label={label}
      title={label}
      className="size-6 rounded-full bg-background pointer-coarse:size-8 text-muted-foreground shadow-sm hover:border-destructive hover:text-destructive dark:bg-background"
      onClick={(event) => {
        event.stopPropagation();
        onClick();
      }}
    >
      <X className="size-3.5" />
    </Button>
  );
}

/** Execution order. */
export function SequenceEdge({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
  selected,
}: EdgeProps) {
  const { t } = useTranslation();
  const { readOnly } = useEditor();
  const { removeEdge } = useCanvas();
  const { slot, active, hovered } = data as unknown as {
    slot: Slot;
    active: boolean;
    hovered: boolean;
  };
  const [path, x, y] = getBezierPath({
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
  });
  return (
    <>
      <BaseEdge
        id={id}
        path={path}
        interactionWidth={24}
        style={{
          strokeWidth: selected || active ? 2.2 : 1.6,
          stroke: active
            ? 'var(--color-emerald-400)'
            : selected
              ? 'var(--primary)'
              : 'color-mix(in oklab, var(--muted-foreground) 60%, transparent)',
        }}
      />
      {!readOnly && (
        <EdgeTools x={x} y={y} visible={Boolean(selected || hovered)}>
          <AddStepButton slot={slot} occupied />
          <RemoveButton
            label={t('workflows.canvas.removeEdge')}
            onClick={() => removeEdge(slot)}
          />
        </EdgeTools>
      )}
    </>
  );
}

/** Where a variable comes from. */
export function DataEdge({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
  selected,
}: EdgeProps) {
  const { t } = useTranslation();
  const { readOnly } = useEditor();
  const { links, removeLink, colorOf, focused, showAll } = useCanvas();
  const { link, hovered } = data as unknown as {
    link: DataLink;
    hovered: boolean;
  };
  const related = link.source === focused || link.target === focused;
  const strong = selected || hovered || related || showAll;
  let [path, x, y] = getBezierPath({
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    curvature: 0.35,
  });
  const cards = useCards();
  const card = useInternalNode(link.target);
  if (card && sourceX + 40 > targetX) {
    const lane = links
      .filter((item) => item.target === link.target)
      .findIndex((item) => item.id === link.id);
    const corners = gutterRoute(
      { x: sourceX, y: sourceY },
      { x: targetX, y: targetY },
      card.internals.positionAbsolute.y,
      Math.max(0, lane) % 5,
      cards,
    );
    path = roundedPath(corners);
    x = corners[1].x;
    y = (corners[1].y + corners[2].y) / 2;
  }
  return (
    <>
      <BaseEdge
        id={id}
        path={path}
        interactionWidth={related || showAll ? 0 : 8}
        style={{
          stroke: colorOf(link.source),
          strokeWidth: selected || related ? 2 : 1.4,
          strokeDasharray: '5 4',
          opacity: strong ? (related || selected || hovered ? 1 : 0.75) : 0.22,
        }}
      />
      {!readOnly && (
        <EdgeTools x={x} y={y} visible={Boolean(selected)}>
          <RemoveButton
            label={t('workflows.canvas.removeLink')}
            onClick={() => removeLink(link)}
          />
        </EdgeTools>
      )}
    </>
  );
}
