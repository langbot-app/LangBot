import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  applyNodeChanges,
  Background,
  BackgroundVariant,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  useNodesInitialized,
  useReactFlow,
  useStore,
  type Connection,
  type Edge,
  type Node,
  type NodeChange,
} from '@xyflow/react';
import '@xyflow/react/dist/base.css';
import {
  Minus,
  Maximize,
  Plus,
  Redo2,
  Spline,
  Undo2,
  Wand2,
} from 'lucide-react';
import { toast } from 'sonner';
import StepActions from './StepActions';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverAnchor,
  PopoverContent,
} from '@/components/ui/popover';
import { Toggle } from '@/components/ui/toggle';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import type { WorkflowGraph, WorkflowStepType } from '@/app/infra/entities/api';
import {
  addStep,
  canConnect,
  connect,
  constantName,
  disconnect,
  removeSteps,
  startsOf,
  stepById,
  updateStep,
  upstreamStarts,
  type Slot,
} from '../lib/flow';
import { netColors, netOf } from '../lib/nets';
import { STEP_META } from '../lib/catalog';
import { layout, NODE_WIDTH } from '../lib/layout';
import {
  addReference,
  dataLinks,
  referenceFor,
  removeReference,
  startColor,
  type DataLink,
} from '../lib/ports';
import { fitCondition } from '../lib/types';
import {
  CanvasProvider,
  RoutesContext,
  type StepPreset,
} from './CanvasContext';
import { useEditor } from './EditorContext';
import { DataEdge, SequenceEdge } from './FlowEdges';
import FlowNode from './FlowNode';
import { useRoutes } from './routes';
import { useDefaultAgent } from './useDefaultAgent';
import overlay from './assistant-overlay.module.css';
import StartBar from './StartBar';
import StepPicker from './StepPicker';

const NODE_TYPES = { step: FlowNode };
const EDGE_TYPES = { sequence: SequenceEdge, data: DataEdge };
const SHOW_ALL_KEY = 'langbot_workflow_lines_all';

function toNodes(graph: WorkflowGraph, current: Node[]): Node[] {
  const known = new Map(current.map((node) => [node.id, node]));
  const onlyStart = startsOf(graph).length === 1;
  return graph.nodes.map((step) => {
    const position = step.position ?? { x: 0, y: 0 };
    const deletable = !(step.type === 'start' && onlyStart);
    const previous = known.get(step.id);
    if (
      previous &&
      previous.position.x === position.x &&
      previous.position.y === position.y &&
      previous.deletable === deletable
    )
      return previous;
    return {
      ...previous,
      id: step.id,
      type: 'step',
      data: previous?.data ?? {},
      position,
      deletable,
    };
  });
}

/** Lower than this there is no room for the toolbar. */
const LOW_CANVAS = 220;
/** Room for the quick actions of the selected step. */
const ACTIONS = 60;
const ACTIONS_HEIGHT = 190;
/** Readable on a phone. */
const PHONE_ZOOM = 0.75;

/** Below this the canvas is squeezed out and keeps its view. */
const MIN_CANVAS = 200;
/** Panes have finished sliding. */
const SETTLE_MS = 260;

/** Leaves room for the starts above and the toolbar below. */
const FIT = {
  maxZoom: 1,
  padding: {
    top: '64px',
    bottom: '72px',
    left: '40px',
    right: '40px',
  },
} as const;

/** Smaller than this, cards are only shapes. */
const READABLE = 0.5;
const FOLLOW_ZOOM = 0.7;

interface Area {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Parts of the canvas the toolbar and the assistant leave free. */
function freeAreas(canvas: HTMLElement, below = 64): Area[] {
  const box = canvas.getBoundingClientRect();
  const low = box.height < LOW_CANVAS;
  const top = low ? 8 : 60;
  const bottom = low ? 8 : below;
  const all = {
    x: 24,
    y: top,
    width: box.width - 48,
    height: box.height - top - bottom,
  };
  const panel = document.querySelector('[data-assistant-panel]');
  if (!panel) return [all];
  const cover = panel.getBoundingClientRect();
  if (
    cover.right <= box.left ||
    cover.left >= box.right ||
    cover.top >= box.bottom
  )
    return [all];
  const left = cover.left - box.left;
  const right = cover.right - box.left;
  const above = cover.top - box.top;
  return [
    { ...all, height: above - top - 16 },
    { ...all, width: left - 40 },
    { ...all, x: right + 16, width: box.width - right - 40 },
  ].filter((area) => area.width > 120 && area.height > 80);
}

/** The view that shows something as large as possible in a free part. */
function viewOf(content: Area, areas: Area[], maxZoom = 1) {
  let best: { x: number; y: number; zoom: number } | null = null;
  for (const area of areas) {
    const zoom = Math.min(
      maxZoom,
      area.width / content.width,
      area.height / content.height,
    );
    if (best && zoom <= best.zoom) continue;
    best = {
      zoom,
      x: area.x + area.width / 2 - (content.x + content.width / 2) * zoom,
      y:
        area.y +
        Math.min(
          area.height / 2 - (content.y + content.height / 2) * zoom,
          // Short content sits at the top, where reading starts.
          24 - content.y * zoom + (area.height - content.height * zoom) / 2,
        ),
    };
  }
  return best;
}

const branchOf = (handle?: string | null) =>
  handle?.startsWith('flow:') ? handle.slice(5) : undefined;

function ToolButton({
  label,
  onClick,
  disabled,
  children,
}: {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  children: React.ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7 @max-3xl/editor:size-9"
          aria-label={label}
          disabled={disabled}
          onClick={onClick}
        >
          {children}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="top">{label}</TooltipContent>
    </Tooltip>
  );
}

function Canvas() {
  const { t } = useTranslation();
  const {
    graph,
    issues,
    setGraph,
    selected,
    select,
    lastRun,
    readOnly,
    preview,
    fitKey,
    compact,
    detailsOpen,
    resources,
    undo,
    redo,
    canUndo,
    canRedo,
  } = useEditor();
  const newAgent = useDefaultAgent();
  const flow = useReactFlow();
  const zoom = useStore((state) => state.transform[2]);
  const wrapper = useRef<HTMLDivElement>(null);
  const [nodes, setNodes] = useState<Node[]>(() => toNodes(graph, []));
  const [edgeId, setEdgeId] = useState<string | null>(null);
  const [hovered, setHovered] = useState<string | null>(null);
  const hoverTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [tracedPort, setTracedPort] = useState<string | null>(null);
  const [hoveredNode, setHoveredNode] = useState<string | null>(null);
  // A pane below leaves too little height for the toolbar.
  const [low, setLow] = useState(false);
  const [showAll, setShowAll] = useState(
    () => localStorage.getItem(SHOW_ALL_KEY) === '1',
  );
  // A step picker opened by dropping a line on the empty canvas or the toolbar.
  const [picker, setPicker] = useState<{
    x: number;
    y: number;
    position: { x: number; y: number };
    slot?: Slot;
  } | null>(null);

  // A fresh handler would invalidate React Flow's memoized edge renderer on every port hover.
  const onEdgeClick = useCallback(
    (_: React.MouseEvent, edge: Edge) => setEdgeId(edge.id),
    [],
  );

  const onEdgeMouseEnter = useCallback((_: React.MouseEvent, edge: Edge) => {
    if (hoverTimer.current) clearTimeout(hoverTimer.current);
    hoverTimer.current = setTimeout(() => {
      setHovered(edge.id);
      hoverTimer.current = null;
    }, 100);
  }, []);

  const onEdgeMouseLeave = useCallback(() => {
    if (hoverTimer.current) clearTimeout(hoverTimer.current);
    hoverTimer.current = null;
    setHovered(null);
  }, []);

  useEffect(
    () => () => {
      if (hoverTimer.current) clearTimeout(hoverTimer.current);
    },
    [],
  );

  // React Flow owns measuring and dragging; the graph owns what is on the canvas.
  useEffect(() => {
    setNodes((current) => toNodes(graph, current));
  }, [graph]);

  useEffect(() => {
    setNodes((current) =>
      current.map((node) =>
        Boolean(node.selected) === (node.id === selected)
          ? node
          : { ...node, selected: node.id === selected },
      ),
    );
  }, [selected]);

  const onNodesChange = useCallback(
    (changes: NodeChange[]) =>
      setNodes((current) =>
        applyNodeChanges(
          changes.filter((change) => change.type !== 'remove'),
          current,
        ),
      ),
    [],
  );

  const links = useMemo(() => dataLinks(graph), [graph]);
  const focused = hoveredNode ?? selected;

  const edges = useMemo<Edge[]>(() => {
    const ran = Object.values(lastRun).sort((a, b) => a.seq - b.seq);
    const followed = new Set(
      ran.slice(1).map((step, i) => `${ran[i].node_id}>${step.node_id}`),
    );
    return [
      ...links
        .filter((link) => stepById(graph, link.source))
        .map((link) => ({
          id: link.id,
          type: 'data',
          source: link.source,
          sourceHandle: `out:${link.key}`,
          target: link.target,
          targetHandle: `in:${link.field}`,
          selected: edgeId === link.id,
          data: { link, hovered: hovered === link.id },
          zIndex: 0,
        })),
      ...graph.edges.map((edge) => {
        const id = `flow:${edge.from}:${edge.branch ?? ''}`;
        return {
          id,
          type: 'sequence',
          source: edge.from,
          sourceHandle: edge.branch ? `flow:${edge.branch}` : 'flow',
          target: edge.to,
          targetHandle: 'flow',
          selected: edgeId === id,
          data: {
            slot: { from: edge.from, branch: edge.branch },
            active: followed.has(`${edge.from}>${edge.to}`),
            hovered: hovered === id,
          },
          zIndex: 1,
        };
      }),
    ];
  }, [graph, links, lastRun, edgeId, hovered]);

  const addAt = useCallback(
    (
      slot: Slot | undefined,
      type: WorkflowStepType,
      at?: { x: number; y: number },
      preset?: StepPreset,
    ) => {
      let position = at;
      if (!position && slot) {
        const source = flow.getNode(slot.from);
        const step = stepById(graph, slot.from);
        const height = source?.measured?.height ?? 120;
        const base = step?.position ?? { x: 0, y: 0 };
        const branches = graph.edges.filter((e) => e.from === slot.from).length;
        position = {
          x: base.x + (slot.branch ? branches * (NODE_WIDTH + 56) : 0),
          y: base.y + height + 72,
        };
      }
      const result = addStep(
        graph,
        type,
        preset?.name ?? t(`workflows.steps.${type}`),
        position ?? { x: 0, y: 0 },
        slot,
      );
      setGraph(() =>
        type === 'set'
          ? updateStep(result.graph, result.id, {
              config: {
                items: [
                  {
                    key: constantName(
                      result.graph,
                      result.id,
                      t('workflows.set.defaultName'),
                    ),
                    type: 'text',
                    value: '',
                  },
                ],
              },
            })
          : type === 'agent'
            ? updateStep(result.graph, result.id, {
                config: {
                  ...STEP_META.agent.defaults(),
                  agent: newAgent(),
                },
              })
            : preset
              ? updateStep(result.graph, result.id, {
                  config: { ...STEP_META[type].defaults(), ...preset.config },
                })
              : result.graph,
      );
      select(result.id);
    },
    [flow, graph, newAgent, select, setGraph, t],
  );

  const removeLink = useCallback(
    (link: DataLink) => {
      if (!link.simple) {
        toast.info(t('workflows.canvas.complexLink'));
        select(link.target);
        return;
      }
      setGraph((current) =>
        removeReference(current, link.target, link.field, link.path),
      );
    },
    [select, setGraph, t],
  );

  const colors = useMemo(() => {
    const byId = new Map(graph.nodes.map((step) => [step.id, step]));
    const parents = new Map<string, string[]>();
    for (const edge of graph.edges)
      parents.set(edge.to, [...(parents.get(edge.to) ?? []), edge.from]);
    const starts = new Map<string, Set<string>>();
    const forNode = (id: string): Set<string> => {
      const cached = starts.get(id);
      if (cached) return cached;
      const result = new Set<string>();
      starts.set(id, result);
      if (byId.get(id)?.type === 'start') result.add(id);
      for (const parent of parents.get(id) ?? [])
        for (const start of forNode(parent)) result.add(start);
      return result;
    };
    return new Map(
      graph.nodes.map((step) => [
        step.id,
        startColor(graph, [...forNode(step.id)][0] ?? ''),
      ]),
    );
  }, [graph]);

  const cards = useMemo(
    () =>
      nodes.map((node) => ({
        left: node.position.x,
        right: node.position.x + (node.measured?.width ?? NODE_WIDTH),
        top: node.position.y,
        bottom: node.position.y + (node.measured?.height ?? 120),
      })),
    [nodes],
  );

  const routes = useRoutes(links, cards);
  const netColor = useMemo(() => netColors(links), [links]);
  const pointed = links.find((link) => link.id === (hovered ?? edgeId));
  const traced = pointed ? netOf(pointed) : tracedPort;

  const context = useMemo(
    () => ({
      links,
      addAt: (slot: Slot, type: WorkflowStepType, preset?: StepPreset) =>
        addAt(slot, type, undefined, preset),
      removeEdge: (slot: Slot) =>
        setGraph((current) => disconnect(current, slot)),
      removeLink,
      colorOf: (id: string) => colors.get(id) ?? '#8b5cf6',
      netColor: (net: string) => netColor.get(net),
      trace: setTracedPort,
    }),
    [links, addAt, setGraph, removeLink, colors, netColor],
  );

  const isFlow = (handle?: string | null) =>
    Boolean(handle && (handle === 'flow' || handle.startsWith('flow:')));

  const isValidConnection = useCallback(
    (connection: Connection | Edge) => {
      const { source, target, sourceHandle, targetHandle } = connection;
      if (!source || !target || source === target) return false;
      if (isFlow(sourceHandle))
        return isFlow(targetHandle) && canConnect(graph, source, target);
      return Boolean(
        sourceHandle?.startsWith('out:') && targetHandle?.startsWith('in:'),
      );
    },
    [graph],
  );

  const onConnect = useCallback(
    ({ source, target, sourceHandle, targetHandle }: Connection) => {
      if (isFlow(sourceHandle)) {
        setGraph((current) =>
          connect(
            current,
            { from: source, branch: branchOf(sourceHandle) },
            target,
          ),
        );
        return;
      }
      const step = stepById(graph, source);
      const key = sourceHandle?.slice(4);
      const field = targetHandle?.slice(3);
      if (!step || !key || !field) return;
      const path = referenceFor(graph, step, key, target);
      if (!path) {
        toast.warning(t('workflows.canvas.notUpstream'));
        return;
      }
      setGraph((current) =>
        fitCondition(addReference(current, target, field, path), target, field),
      );
      select(target);
    },
    [graph, select, setGraph, t],
  );

  const tidy = () => {
    const sizes = Object.fromEntries(
      nodes.map((node) => [node.id, node.measured?.height]),
    );
    setGraph((current) => layout(current, sizes));
    setTimeout(() => void flow.fitView({ ...FIT, duration: 250 }), 160);
  };

  // A new workflow: leave room for the templates below its start.
  const showOnly = useCallback(
    (only: Node, duration?: number) =>
      void flow.setViewport(
        {
          x:
            wrapper.current!.clientWidth / 2 - only.position.x - NODE_WIDTH / 2,
          y: 72 - only.position.y,
          zoom: 1,
        },
        { duration },
      ),
    [flow],
  );

  // Show the whole workflow once its steps have been measured.
  const measured = useNodesInitialized();
  const placed = useRef(false);
  useEffect(() => {
    const box = wrapper.current?.getBoundingClientRect();
    if (!measured || placed.current || !box) return;
    placed.current = true;
    if (nodes.length === 1) showOnly(nodes[0]);
    else
      void flow.fitView(FIT).then(() => {
        const first = nodes.find((node) => node.id === startsOf(graph)[0]?.id);
        if (!compact || !first || flow.getZoom() >= PHONE_ZOOM) return;
        // The whole workflow would be unreadable: open on its first start.
        void flow.setViewport({
          x: box.width / 2 - (first.position.x + NODE_WIDTH / 2) * PHONE_ZOOM,
          y: 72 - first.position.y * PHONE_ZOOM,
          zoom: PHONE_ZOOM,
        });
      });
  }, [measured, nodes, flow, graph, compact, showOnly]);

  // Panes open beside the canvas: scale the view with it so the same part stays
  // visible. Panes slide, so this follows them frame by frame.
  useEffect(() => {
    const box = wrapper.current;
    if (!box) return;
    let last = box.clientWidth;
    let lastHeight = box.clientHeight;
    const observer = new ResizeObserver(() => {
      const width = box.clientWidth;
      const height = box.clientHeight;
      if (width < MIN_CANVAS || !height) return;
      const previousWidth = last;
      const previousHeight = lastHeight;
      last = width;
      lastHeight = height;
      setLow(height < LOW_CANVAS);
      if (
        !placed.current ||
        previousWidth < MIN_CANVAS ||
        !previousHeight ||
        (previousWidth === width && previousHeight === height)
      )
        return;
      // setViewport bypasses the wheel zoom limits. A phone-to-desktop
      // resize must not turn a 100% template into a cropped 300% preview.
      const { x, y, zoom: scale } = flow.getViewport();
      const nextScale = Math.max(
        0.1,
        Math.min((scale * width) / previousWidth, Math.max(scale, FIT.maxZoom)),
      );
      const ratio = nextScale / scale;
      void flow.setViewport({
        x: width / 2 + (x - previousWidth / 2) * ratio,
        y: height / 2 + (y - previousHeight / 2) * ratio,
        zoom: nextScale,
      });
    });
    observer.observe(box);
    return () => observer.disconnect();
  }, [flow]);

  // Settings open beside the canvas: keep the selected step in view.
  useEffect(() => {
    if (!selected) return;
    const timer = setTimeout(() => {
      const node = flow.getInternalNode(selected);
      const box = wrapper.current?.getBoundingClientRect();
      if (!node || !box) return;
      const { x, y, zoom: scale } = flow.getViewport();
      const left = node.internals.positionAbsolute.x * scale + x;
      const right = left + (node.measured.width ?? NODE_WIDTH) * scale;
      const top = node.internals.positionAbsolute.y * scale + y;
      const bottom =
        top +
        Math.max(
          (node.measured.height ?? 120) * scale,
          compact ? 0 : ACTIONS_HEIGHT,
        );
      // Opening the compact step panel moves the actions out of the graph.
      const aside = compact ? 24 : ACTIONS;
      let dx = right > box.width - aside ? box.width - aside - right : 0;
      if (left + dx < 24) dx = 24 - left;
      const limit =
        box.height - (compact && box.height >= LOW_CANVAS ? 64 : 16);
      let dy = Math.min(0, limit - bottom);
      const above =
        (box.height < LOW_CANVAS ? 14 : 68) +
        (compact && !detailsOpen ? ACTIONS : 0);
      if (top + dy < above) dy = above - top;
      if (dx || dy)
        void flow.setViewport(
          { x: x + dx, y: y + dy, zoom: scale },
          { duration: 200 },
        );
    }, SETTLE_MS);
    return () => clearTimeout(timer);
  }, [selected, flow, compact, detailsOpen]);

  // Follow a draft as its steps appear, until the user looks elsewhere.
  const following = useRef(false);
  const previewing = Boolean(preview);
  useEffect(() => {
    following.current = previewing;
  }, [previewing]);
  const newest = preview?.writing ?? [...(preview?.changed ?? [])].at(-1);
  const drafted = preview?.done;
  const changedIds = preview ? [...preview.changed].join() : '';
  const followed = previewing
    ? `${graph.nodes.length}:${newest}:${drafted}:${changedIds}`
    : null;
  const changesOnly = Boolean(preview?.update);
  useEffect(() => {
    if (!followed) return;
    // Once new cards have been measured.
    const timer = setTimeout(() => {
      const canvas = wrapper.current;
      if (!following.current || !canvas) return;
      const areas = freeAreas(canvas, drafted ? undefined : 96);
      const bounds = (ids?: string[]) => {
        const shown = flow
          .getNodes()
          .filter((node) => !ids || ids.includes(node.id));
        return shown.length ? flow.getNodesBounds(shown) : null;
      };
      const changed = changedIds.split(',').filter(Boolean);
      const target = bounds(
        changesOnly && changed.length ? changed : undefined,
      );
      let view = target && viewOf(target, areas);
      const latest = newest ? bounds([newest]) : null;
      if (latest && (!view || view.zoom < READABLE) && (!drafted || compact))
        view = viewOf(latest, areas, compact ? PHONE_ZOOM : FOLLOW_ZOOM);
      if (view) void flow.setViewport(view, { duration: 300 });
    }, 80);
    return () => clearTimeout(timer);
  }, [followed, changedIds, changesOnly, newest, drafted, flow, compact]);

  const locked = preview?.locked ?? false;
  // Floating controls can cover a whole neighboring card on a small canvas.
  const dockedStep =
    compact && detailsOpen && selected && !locked
      ? stepById(graph, selected)
      : null;
  // Show all of it once it is ready to be looked at: a draft waiting to be
  // confirmed, what was saved, or what was there before.
  const ready = previewing && !locked && Boolean(drafted);
  const before = useRef({ ready, previewing, fitKey });
  const fitTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => {
    const last = before.current;
    before.current = { ready, previewing, fitKey };
    const written = ready && !last.ready;
    const ended = last.previewing && !previewing;
    if (!written && !ended && last.fitKey === fitKey) return;
    following.current = false;
    setEdgeId(null);
    // The panes have moved and the cards have their final size by then. Leaving
    // the preview right after must not call it off.
    clearTimeout(fitTimer.current);
    fitTimer.current = setTimeout(() => {
      const all = flow.getNodes();
      if (all.length === 1) showOnly(all[0], 400);
      else
        void flow.fitView({
          ...FIT,
          // The note about the draft lies below the starts on phones.
          padding:
            compact && previewing
              ? { ...FIT.padding, top: '124px' }
              : FIT.padding,
          duration: 600,
        });
    }, SETTLE_MS + 80);
  }, [ready, previewing, fitKey, flow, compact, showOnly]);
  useEffect(() => () => clearTimeout(fitTimer.current), []);

  const focusStep = (ids: string | string[]) => {
    const [id] = [ids].flat();
    select(id);
    // Wait until a new step has been measured.
    setTimeout(() => {
      const box = wrapper.current?.getBoundingClientRect();
      const node = flow.getInternalNode(id);
      if (compact && box && node) {
        // Fitting into what is left beside a pane would be unreadable.
        const { x, y } = node.internals.positionAbsolute;
        void flow.setViewport(
          {
            x: box.width / 2 - (x + NODE_WIDTH / 2) * PHONE_ZOOM,
            y: (box.height < LOW_CANVAS ? 14 : 68) - y * PHONE_ZOOM,
            zoom: PHONE_ZOOM,
          },
          { duration: 250 },
        );
        return;
      }
      void flow.fitView({
        ...FIT,
        nodes: [ids].flat().map((item) => ({ id: item })),
        duration: 250,
      });
    }, SETTLE_MS);
  };

  return (
    <CanvasProvider
      value={context}
      issues={issues}
      focused={focused}
      traced={traced}
      showAll={showAll}
    >
      <RoutesContext.Provider value={routes}>
        <div className="flex h-full min-h-0 flex-col overflow-hidden">
          <div
            ref={wrapper}
            className="@container/canvas relative min-h-0 flex-1 overflow-hidden bg-[var(--workflow-canvas)]"
            data-testid="workflow-canvas"
            onKeyDown={(event) => {
              const target = event.target as HTMLElement;
              if (
                readOnly ||
                !(event.ctrlKey || event.metaKey) ||
                target.closest('input,textarea,[contenteditable=true]')
              )
                return;
              const key = event.key.toLowerCase();
              if (key === 'z' && !event.shiftKey) undo();
              else if (key === 'y' || (key === 'z' && event.shiftKey)) redo();
              else return;
              event.preventDefault();
            }}
          >
            {locked && (
              <div aria-hidden="true" className={overlay.band}>
                <i />
              </div>
            )}
            <ReactFlow
              nodes={nodes}
              edges={edges}
              nodeTypes={NODE_TYPES}
              edgeTypes={EDGE_TYPES}
              onNodesChange={onNodesChange}
              onMoveStart={(event) => {
                if (event) following.current = false;
              }}
              onNodeClick={(event, node) => {
                // Tapping a port starts or ends a connection.
                if (
                  (event.target as HTMLElement).closest('.react-flow__handle')
                )
                  return;
                setEdgeId(null);
                select(node.id);
              }}
              onNodeMouseEnter={(_, node) => setHoveredNode(node.id)}
              onNodeMouseLeave={() => setHoveredNode(null)}
              onNodeDragStop={(_, __, dragged) =>
                setGraph((current) => {
                  const moved = new Map(
                    dragged.map((node) => [node.id, node.position]),
                  );
                  const changed = current.nodes.some((node) => {
                    const next = moved.get(node.id);
                    return (
                      next &&
                      (next.x !== node.position?.x ||
                        next.y !== node.position?.y)
                    );
                  });
                  return changed
                    ? {
                        ...current,
                        nodes: current.nodes.map((node) =>
                          moved.has(node.id)
                            ? {
                                ...node,
                                position: {
                                  x: Math.round(moved.get(node.id)!.x),
                                  y: Math.round(moved.get(node.id)!.y),
                                },
                              }
                            : node,
                        ),
                      }
                    : current;
                })
              }
              onNodesDelete={(deleted) => {
                setGraph((current) =>
                  removeSteps(
                    current,
                    deleted.map((node) => node.id),
                  ),
                );
                select(null);
              }}
              onEdgesDelete={(deleted) => {
                for (const edge of deleted) {
                  // Edges that go with a deleted step are handled there.
                  if (edge.id !== edgeId) continue;
                  if (edge.type === 'data')
                    removeLink((edge.data as { link: DataLink }).link);
                  else
                    setGraph((current) =>
                      disconnect(current, (edge.data as { slot: Slot }).slot),
                    );
                }
                setEdgeId(null);
              }}
              onEdgeClick={onEdgeClick}
              onEdgeMouseEnter={onEdgeMouseEnter}
              onEdgeMouseLeave={onEdgeMouseLeave}
              onPaneClick={() => {
                select(null);
                setEdgeId(null);
              }}
              isValidConnection={isValidConnection}
              onConnect={onConnect}
              onConnectEnd={(event, state) => {
                if (
                  state.toNode ||
                  !state.fromNode ||
                  state.fromHandle?.type !== 'source' ||
                  !isFlow(state.fromHandle.id)
                )
                  return;
                const point =
                  'changedTouches' in event ? event.changedTouches[0] : event;
                const box = wrapper.current!.getBoundingClientRect();
                setPicker({
                  x: point.clientX - box.left,
                  y: point.clientY - box.top,
                  position: flow.screenToFlowPosition({
                    x: point.clientX,
                    y: point.clientY,
                  }),
                  slot: {
                    from: state.fromNode.id,
                    branch: branchOf(state.fromHandle.id),
                  },
                });
              }}
              nodesDraggable={!readOnly}
              nodesConnectable={!readOnly}
              edgesFocusable={!readOnly}
              deleteKeyCode={readOnly ? null : ['Delete', 'Backspace']}
              connectionRadius={28}
              minZoom={0.1}
              maxZoom={1.6}
              style={{
                ['--xy-attribution-background-color' as string]: 'transparent',
              }}
            >
              <Background
                variant={BackgroundVariant.Dots}
                gap={18}
                size={1.4}
                color="var(--workflow-dot)"
              />
              {graph.nodes.length > 8 && !compact && (
                <MiniMap
                  pannable
                  zoomable
                  position="bottom-left"
                  className="!m-3 overflow-hidden rounded-(--lb-radius-card) !bg-card border border-border/70 shadow-(--lb-shadow-selected-card)"
                  maskColor="color-mix(in oklab, var(--muted) 60%, transparent)"
                  nodeColor={(node) => `${context.colorOf(node.id)}99`}
                  style={{ width: 150, height: 100 }}
                />
              )}
            </ReactFlow>
            <div
              hidden={low || locked}
              className="pointer-events-none absolute inset-x-3 top-3 z-10 flex [&[hidden]]:hidden"
            >
              <StartBar onFocus={focusStep} />
            </div>
            <div
              hidden={low || locked}
              className="absolute bottom-3 left-1/2 z-10 flex max-w-[calc(100%-1.5rem)] -translate-x-1/2 items-center [&[hidden]]:hidden gap-1 rounded-(--lb-radius-card) bg-card p-1 border border-border/70 shadow-(--lb-shadow-selected-card)"
            >
              <div className="flex items-center @max-3xl/editor:hidden">
                <ToolButton
                  label={t('workflows.canvas.zoomOut')}
                  onClick={() => void flow.zoomOut({ duration: 150 })}
                >
                  <Minus className="size-4" />
                </ToolButton>
                <span className="w-10 text-center text-xs text-muted-foreground tabular-nums">
                  {Math.round(zoom * 100)}%
                </span>
                <ToolButton
                  label={t('workflows.canvas.zoomIn')}
                  onClick={() => void flow.zoomIn({ duration: 150 })}
                >
                  <Plus className="size-4" />
                </ToolButton>
              </div>
              <ToolButton
                label={t('workflows.canvas.reset')}
                onClick={() => void flow.fitView({ ...FIT, duration: 250 })}
              >
                <Maximize className="size-4" />
              </ToolButton>
              {!readOnly && (
                <>
                  <span className="w-1 shrink-0" aria-hidden />
                  <ToolButton
                    label={t('workflows.canvas.undo')}
                    disabled={!canUndo}
                    onClick={undo}
                  >
                    <Undo2 className="size-4" />
                  </ToolButton>
                  <ToolButton
                    label={t('workflows.canvas.redo')}
                    disabled={!canRedo}
                    onClick={redo}
                  >
                    <Redo2 className="size-4" />
                  </ToolButton>
                  <ToolButton label={t('workflows.canvas.tidy')} onClick={tidy}>
                    <Wand2 className="size-4" />
                  </ToolButton>
                </>
              )}
              <span className="w-1 shrink-0" aria-hidden />
              <Tooltip>
                <TooltipTrigger asChild>
                  <span>
                    <Toggle
                      size="sm"
                      pressed={showAll}
                      className="size-7 min-w-0 px-0 @max-3xl/editor:size-9"
                      aria-label={t('workflows.canvas.allLines')}
                      onPressedChange={(value) => {
                        setShowAll(value);
                        localStorage.setItem(SHOW_ALL_KEY, value ? '1' : '0');
                      }}
                    >
                      <Spline className="size-4" />
                    </Toggle>
                  </span>
                </TooltipTrigger>
                <TooltipContent side="top" className="max-w-64">
                  <p className="font-medium">
                    {t('workflows.canvas.allLines')}
                  </p>
                  {t('workflows.canvas.allLinesHint')}
                </TooltipContent>
              </Tooltip>
              {!readOnly && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-7 gap-1.5 px-2 text-xs @max-3xl/editor:size-9"
                  aria-label={t('workflows.canvas.addStep')}
                  onClick={() => {
                    const box = wrapper.current!.getBoundingClientRect();
                    setPicker({
                      x: box.width / 2,
                      y: box.height - 56,
                      position: flow.screenToFlowPosition({
                        x: box.left + box.width / 2 - NODE_WIDTH / 2,
                        y: box.top + box.height / 2,
                      }),
                    });
                  }}
                >
                  <Plus className="size-3.5 @max-3xl/editor:size-4" />
                  <span className="@max-3xl/editor:hidden">
                    {t('workflows.canvas.addStep')}
                  </span>
                </Button>
              )}
            </div>
            <div
              hidden={locked}
              className="[&[hidden]]:hidden pointer-events-none absolute right-3 bottom-6 z-10 flex gap-3 @max-6xl/canvas:hidden rounded-(--lb-radius-button) bg-card/90 px-2.5 py-1.5 text-xs text-muted-foreground"
            >
              <span className="flex items-center gap-1.5">
                <span className="w-5 border-t-2 border-muted-foreground/60" />
                {t('workflows.canvas.legendFlow')}
              </span>
              <span className="flex items-center gap-1.5">
                <span className="w-5 border-t-2 border-[color:var(--workflow-line-1)]" />
                {t('workflows.canvas.legendData')}
              </span>
            </div>
            <Popover
              open={picker !== null}
              onOpenChange={(open) => !open && setPicker(null)}
            >
              <PopoverAnchor asChild>
                <div
                  className="pointer-events-none absolute size-px"
                  style={{ left: picker?.x ?? 0, top: picker?.y ?? 0 }}
                />
              </PopoverAnchor>
              <PopoverContent
                className="w-auto p-0"
                side="bottom"
                align="start"
              >
                <StepPicker
                  available={resources.availableTypes}
                  allowTerminal
                  starts={
                    picker?.slot
                      ? upstreamStarts(graph, picker.slot.from)
                      : startsOf(graph)
                  }
                  onPick={(type, preset) => {
                    if (!picker) return;
                    addAt(
                      picker.slot,
                      type,
                      {
                        x:
                          picker.position.x -
                          (picker.slot ? NODE_WIDTH / 2 : 0),
                        y: picker.position.y,
                      },
                      preset,
                    );
                    setPicker(null);
                  }}
                />
              </PopoverContent>
            </Popover>
          </div>
          {dockedStep && <StepActions key={dockedStep.id} step={dockedStep} />}
        </div>
      </RoutesContext.Provider>
    </CanvasProvider>
  );
}

export default function FlowCanvas() {
  return (
    <ReactFlowProvider>
      <Canvas />
    </ReactFlowProvider>
  );
}
