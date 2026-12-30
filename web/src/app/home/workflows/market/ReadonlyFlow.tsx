import { createElement, memo, useEffect, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Background,
  BackgroundVariant,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  useStore,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react';
import '@xyflow/react/dist/base.css';
import { CircleAlert } from 'lucide-react';
import type { WorkflowGraph, WorkflowStep } from '@/app/infra/entities/api';
import { cn } from '@/lib/utils';
import { EMPTY_RESOURCES, type EditorResources } from '../editor/EditorContext';
import { startIcon, stepSummary, useStepTitle } from '../editor/summary';
import { STEP_META, stepBranches } from '../lib/catalog';
import { NODE_WIDTH, normalize } from '../lib/layout';

const ROW = 104;
const plainLabel = (path: string) => ({ text: path });

type StepData = { step: WorkflowStep; title: string; summary: string };

function StepNodeView({ data }: NodeProps<Node<StepData>>) {
  const { step, title, summary } = data;
  const isStart = step.type === 'start';
  return (
    <div
      className="rounded-xl border bg-[var(--workflow-node)] text-card-foreground shadow-sm"
      style={{ width: NODE_WIDTH }}
    >
      {!isStart && (
        <Handle
          type="target"
          position={Position.Top}
          isConnectable={false}
          className="!size-2 !border-muted-foreground/50 !bg-background"
        />
      )}
      <div className="flex items-center gap-2.5 px-3 py-2.5">
        <span
          className={cn(
            'grid size-8 shrink-0 place-items-center rounded-lg',
            isStart
              ? 'bg-(--lb-selection) text-(--lb-link)'
              : STEP_META[step.type]?.tone,
          )}
        >
          {createElement(
            isStart
              ? startIcon(step)
              : (STEP_META[step.type]?.icon ?? CircleAlert),
            { className: 'size-4' },
          )}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium">{title}</span>
          {summary && (
            <span className="block truncate text-xs text-muted-foreground">
              {summary}
            </span>
          )}
        </span>
      </div>
      <Handle
        type="source"
        position={Position.Bottom}
        isConnectable={false}
        className="!size-2 !border-muted-foreground/50 !bg-background"
      />
    </div>
  );
}

const nodeTypes = { step: memo(StepNodeView) };

const previewFit = {
  padding: { top: '12%', bottom: '12%', left: '6%', right: '52px' },
  maxZoom: 1,
} as const;

function Canvas({
  graph,
  resources,
}: {
  graph: WorkflowGraph;
  resources: EditorResources;
}) {
  const { t } = useTranslation();
  const title = useStepTitle();
  const { fitView } = useReactFlow();
  const width = useStore((state) => state.width);
  const height = useStore((state) => state.height);

  // The sidebar and the assistant can resize the pane without resizing the window.
  useEffect(() => {
    if (!width || !height) return;
    const frame = requestAnimationFrame(() => void fitView(previewFit));
    return () => cancelAnimationFrame(frame);
  }, [fitView, width, height, graph]);
  const { nodes, edges } = useMemo(() => {
    const placed = normalize(graph);
    // Editor rows leave room for inputs and outputs; these nodes are short.
    const rows = Array.from(
      new Set(placed.nodes.map((node) => node.position?.y ?? 0)),
    ).sort((a, b) => a - b);
    const nodes: Node<StepData>[] = placed.nodes.map((step) => ({
      id: step.id,
      type: 'step',
      position: {
        x: step.position?.x ?? 0,
        y: rows.indexOf(step.position?.y ?? 0) * ROW,
      },
      data: {
        step,
        title: title(step),
        summary: stepSummary(step, t, resources, plainLabel),
      },
      draggable: false,
      selectable: false,
      connectable: false,
    }));
    const byId = new Map(placed.nodes.map((step) => [step.id, step]));
    const edges: Edge[] = placed.edges.map((edge, index) => {
      const from = byId.get(edge.from);
      const label =
        edge.branch && from
          ? (stepBranches(from, t('workflows.branches.else'), (i) =>
              t('workflows.branches.unnamed', { index: i + 1 }),
            )?.find((branch) => branch.id === edge.branch)?.label ??
            edge.branch)
          : undefined;
      return {
        id: `${edge.from}-${edge.to}-${edge.branch ?? ''}-${index}`,
        source: edge.from,
        target: edge.to,
        type: 'smoothstep',
        label,
        labelBgPadding: [6, 3] as [number, number],
        labelBgBorderRadius: 6,
        labelStyle: { fontSize: 11, fill: 'var(--muted-foreground)' },
        labelBgStyle: { fill: 'var(--background)' },
        markerEnd: { type: MarkerType.ArrowClosed, width: 14, height: 14 },
        style: { strokeWidth: 1.5 },
      };
    });
    return { nodes, edges };
  }, [graph, resources, t, title]);
  return (
    <ReactFlow
      nodes={nodes}
      edges={edges}
      nodeTypes={nodeTypes}
      fitView
      fitViewOptions={previewFit}
      minZoom={0.2}
      maxZoom={1.5}
      nodesDraggable={false}
      nodesConnectable={false}
      elementsSelectable={false}
      zoomOnScroll={false}
      preventScrolling={false}
      proOptions={{ hideAttribution: true }}
    >
      <Background variant={BackgroundVariant.Dots} gap={18} size={1} />
      <Controls
        showInteractive={false}
        position="bottom-right"
        className="!m-2 overflow-hidden rounded-(--lb-radius-button) border border-border/70 !bg-card"
      />
    </ReactFlow>
  );
}

/** A workflow to look at, not edit: compact steps laid out like the editor. */
export default function ReadonlyFlow({
  graph,
  resources = EMPTY_RESOURCES,
  className,
}: {
  graph: WorkflowGraph;
  resources?: EditorResources;
  className?: string;
}) {
  return (
    <div
      className={cn(
        'relative overflow-hidden rounded-(--lb-radius-card) border border-border/70 bg-[var(--workflow-canvas)]',
        className,
      )}
      data-testid="workflow-readonly-canvas"
    >
      <ReactFlowProvider>
        <Canvas graph={graph} resources={resources} />
      </ReactFlowProvider>
    </div>
  );
}
