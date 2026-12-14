import { useTranslation } from 'react-i18next';
import {
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  useStore,
  type EdgeProps,
} from '@xyflow/react';
import { X } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import { stepById, type Slot } from '../lib/flow';
import { netOf } from '../lib/nets';
import type { DataLink } from '../lib/ports';
import { roundedPath } from '../lib/route';
import AddStepButton from './AddStepButton';
import { useCanvas, useRoute } from './CanvasContext';
import { useEditor } from './EditorContext';
import { useStepTitle } from './summary';
import { useOutputLabel } from './variables';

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
          'nodrag nopan absolute flex items-center gap-1 transition-opacity',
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

/** Keep off-screen edges in the layout, but make them cheaper to look at. */
function useEdgeOutsideViewport(
  sourceX: number,
  sourceY: number,
  targetX: number,
  targetY: number,
) {
  const [x, y, zoom] = useStore((state) => state.transform);
  const width = useStore((state) => state.width);
  const height = useStore((state) => state.height);
  const padding = 120;
  const left = Math.min(sourceX, targetX) * zoom + x;
  const right = Math.max(sourceX, targetX) * zoom + x;
  const top = Math.min(sourceY, targetY) * zoom + y;
  const bottom = Math.max(sourceY, targetY) * zoom + y;
  return (
    right < -padding ||
    left > width + padding ||
    bottom < -padding ||
    top > height + padding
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
              : 'color-mix(in oklab, var(--muted-foreground) 75%, transparent)',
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
  const { graph, readOnly } = useEditor();
  const { removeLink, netColor, focused, showAll, traced } = useCanvas();
  const outsideViewport = useEdgeOutsideViewport(
    sourceX,
    sourceY,
    targetX,
    targetY,
  );
  const outputLabel = useOutputLabel();
  const title = useStepTitle();
  const { link, hovered } = data as unknown as {
    link: DataLink;
    hovered: boolean;
  };
  const net = netOf(link);
  const related = link.source === focused || link.target === focused;
  const strong = traced ? traced === net : related || showAll;
  const color = netColor(net);
  const route = useRoute(id);
  let [path, x, y] = getBezierPath({
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    curvature: 0.35,
  });
  // Leave the ports free to start a line from.
  let grip = path;
  if (route) {
    const { points } = route;
    path = roundedPath(points, 8, route.tee);
    grip = roundedPath([
      { ...points[0], x: points[0].x + 8 },
      ...points.slice(1, -1),
      { ...points[points.length - 1], x: points[points.length - 1].x - 8 },
    ]);
    // Between the turns closest to the target, away from shared stretches.
    const [from, to] = points.slice(-4, -2);
    x = (from.x + to.x) / 2;
    y = (from.y + to.y) / 2;
  }
  const source = stepById(graph, link.source);
  return (
    <>
      <path
        d={path}
        fill="none"
        stroke="var(--workflow-canvas)"
        strokeWidth={strong ? 4.5 : 0}
        pointerEvents="none"
      />
      <BaseEdge
        id={id}
        path={path}
        interactionWidth={0}
        style={{
          stroke: color,
          strokeWidth: traced === net ? 2.5 : strong ? 2 : 1.5,
          opacity:
            outsideViewport && !strong && !selected
              ? 0.18
              : strong
                ? 1
                : traced
                  ? 0.1
                  : 'var(--workflow-line-idle)',
          transition: 'opacity 120ms',
        }}
      />
      {route?.joints.map((joint, index) => (
        <circle
          key={index}
          cx={joint.x}
          cy={joint.y}
          r={3.5}
          fill={color}
          style={{
            opacity:
              outsideViewport && !strong && !selected
                ? 0.18
                : strong
                  ? 1
                  : traced
                    ? 0.1
                    : 'var(--workflow-line-idle)',
          }}
          pointerEvents="none"
        />
      ))}
      <path
        d={grip}
        fill="none"
        strokeOpacity={0}
        strokeWidth={10}
        className="react-flow__edge-interaction"
      />
      {(hovered || selected) && (
        <EdgeTools x={x} y={y} visible>
          <Badge
            variant="outline"
            className="pointer-events-none gap-1.5 bg-background font-normal shadow-sm"
            data-testid="line-label"
          >
            <span
              className="size-2 rounded-full"
              style={{ backgroundColor: color }}
            />
            {source && `${title(source)} · `}
            {outputLabel(link.key)}
          </Badge>
          {!readOnly && selected && (
            <RemoveButton
              label={t('workflows.canvas.removeLink')}
              onClick={() => removeLink(link)}
            />
          )}
        </EdgeTools>
      )}
    </>
  );
}
