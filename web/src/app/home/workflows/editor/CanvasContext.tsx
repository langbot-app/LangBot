import { createContext, useContext, useMemo, type ReactNode } from 'react';
import type { WorkflowIssue, WorkflowStepType } from '@/app/infra/entities/api';
import { indexCardIssues, indexCardLinks } from '../lib/cardLookups';
import type { Slot } from '../lib/flow';
import type { DataLink } from '../lib/ports';
import type { Route } from '../lib/route';

/** A step that comes with a name and some of its settings. */
export interface StepPreset {
  name: string;
  config: Record<string, unknown>;
}

export interface CanvasState {
  links: DataLink[];
  /** Slot whose step picker is open. */
  addAt: (slot: Slot, type: WorkflowStepType, preset?: StepPreset) => void;
  removeEdge: (slot: Slot) => void;
  removeLink: (link: DataLink) => void;
  colorOf: (stepId: string) => string;
  /** Colour of a variable; undefined while nothing uses it. */
  netColor: (net: string) => string | undefined;
  trace: (net: string | null) => void;
}

const CanvasContext = createContext<CanvasState | null>(null);
// Only cards need these indexes. New validation results need not invalidate edge consumers.
const CardIndexContext = createContext<{
  links: ReturnType<typeof indexCardLinks>;
  issues: ReturnType<typeof indexCardIssues>;
}>({ links: new Map(), issues: new Map() });

export const useCardIndex = () => useContext(CardIndexContext);

// A pointer moving between cards changes which neighbors are highlighted,
// not how unrelated cards render their fields and ports.
const HighlightedCards = createContext<ReadonlySet<string> | undefined>(
  undefined,
);

export const useCardHighlight = (id: string) =>
  useContext(HighlightedCards)?.has(id) ?? false;

const LineDisplayContext = createContext<{
  focused: string | null;
  traced: string | null;
  showAll: boolean;
}>({
  focused: null,
  traced: null,
  showAll: false,
});

export const useLineDisplay = () => useContext(LineDisplayContext);

/** Tracing a port changes data lines, not the cards that provide the ports. */
export function CanvasProvider({
  value,
  issues,
  focused,
  traced,
  showAll,
  children,
}: {
  value: CanvasState;
  issues: WorkflowIssue[];
  focused: string | null;
  traced: string | null;
  showAll: boolean;
  children: ReactNode;
}) {
  const links = useMemo(() => indexCardLinks(value.links), [value.links]);
  const notes = useMemo(() => indexCardIssues(issues), [issues]);
  const cards = useMemo(() => ({ links, issues: notes }), [links, notes]);
  const display = useMemo(
    () => ({ focused, traced, showAll }),
    [focused, traced, showAll],
  );
  const highlighted =
    focused === null ? undefined : links.get(focused)?.neighbors;
  return (
    <CanvasContext.Provider value={value}>
      <LineDisplayContext.Provider value={display}>
        <CardIndexContext.Provider value={cards}>
          <HighlightedCards.Provider value={highlighted}>
            {children}
          </HighlightedCards.Provider>
        </CardIndexContext.Provider>
      </LineDisplayContext.Provider>
    </CanvasContext.Provider>
  );
}

/** Paths of the variable lines; they change while cards are dragged. */
export const RoutesContext = createContext<Map<string, Route>>(new Map());

export const useRoute = (id: string) => useContext(RoutesContext).get(id);

export const useRouteMap = () => useContext(RoutesContext);

export function useCanvas(): CanvasState {
  const value = useContext(CanvasContext);
  if (!value) throw new Error('useCanvas must be used inside the canvas');
  return value;
}
