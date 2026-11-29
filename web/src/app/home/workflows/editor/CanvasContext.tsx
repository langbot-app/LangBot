import { createContext, useContext } from 'react';
import type { WorkflowStepType } from '@/app/infra/entities/api';
import type { Slot } from '../lib/flow';
import type { DataLink } from '../lib/ports';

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

export function useCanvas(): CanvasState {
  const value = useContext(CanvasContext);
  if (!value) throw new Error('useCanvas must be used inside the canvas');
  return value;
}
