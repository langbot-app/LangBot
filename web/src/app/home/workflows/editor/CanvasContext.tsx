import { createContext, useContext } from 'react';
import type { WorkflowStepType } from '@/app/infra/entities/api';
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
  /** Step whose variable lines stand out. */
  focused: string | null;
  showAll: boolean;
  /** Slot whose step picker is open. */
  addAt: (slot: Slot, type: WorkflowStepType, preset?: StepPreset) => void;
  removeEdge: (slot: Slot) => void;
  removeLink: (link: DataLink) => void;
  colorOf: (stepId: string) => string;
  /** Colour of a variable; undefined while nothing uses it. */
  netColor: (net: string) => string | undefined;
  /** Variable being looked at: its lines stand out from all others. */
  traced: string | null;
  trace: (net: string | null) => void;
}

export const CanvasContext = createContext<CanvasState | null>(null);

/** Paths of the variable lines; they change while cards are dragged. */
export const RoutesContext = createContext<Map<string, Route>>(new Map());

export const useRoute = (id: string) => useContext(RoutesContext).get(id);

export const useRouteMap = () => useContext(RoutesContext);

export function useCanvas(): CanvasState {
  const value = useContext(CanvasContext);
  if (!value) throw new Error('useCanvas must be used inside the canvas');
  return value;
}
