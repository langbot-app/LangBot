import { createContext, useContext } from 'react';
import type { WorkflowStepType } from '@/app/infra/entities/api';
import type { Slot } from '../lib/flow';
import type { DataLink } from '../lib/ports';
import type { Box } from '../lib/route';

export interface CanvasState {
  links: DataLink[];
  /** Step whose variable lines stand out. */
  focused: string | null;
  showAll: boolean;
  /** Slot whose step picker is open. */
  addAt: (slot: Slot, type: WorkflowStepType) => void;
  removeEdge: (slot: Slot) => void;
  removeLink: (link: DataLink) => void;
  colorOf: (stepId: string) => string;
}

export const CanvasContext = createContext<CanvasState | null>(null);

/** Where the cards are, for lines to go around; changes while dragging. */
export const CardsContext = createContext<Box[]>([]);

export const useCards = () => useContext(CardsContext);

export function useCanvas(): CanvasState {
  const value = useContext(CanvasContext);
  if (!value) throw new Error('useCanvas must be used inside the canvas');
  return value;
}
