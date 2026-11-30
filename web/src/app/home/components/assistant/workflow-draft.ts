import { useSyncExternalStore } from 'react';
import type { WorkflowStep } from '@/app/infra/entities/api';
import type { DraftEdge, WorkflowDraft } from '@/app/home/workflows/lib/draft';

/** What the server says changed in the draft the assistant is writing. */
export interface DraftChanges {
  id: string;
  version: number;
  done: boolean;
  nodes: WorkflowStep[];
  writing?: WorkflowStep | null;
  workflow_uuid?: string;
  remove?: string[];
  edges?: DraftEdge[];
}

interface State {
  id: string;
  version: number;
  /** Once the draft says which workflow it changes. */
  named: string | null;
  workflowId: string | null;
  nodes: Map<string, WorkflowStep>;
  remove: string[];
  edges?: DraftEdge[];
  writing: WorkflowStep | null;
  done: boolean;
  /** The draft before this one stays visible until this one is complete. */
  before: State | null;
}

/** Steps that arrive together appear one after another. */
const REVEAL_MS = 90;

let state: State | null = null;
let dismissed: string | null = null;
let held = false;
let working = false;
let shown = new Set<string>();
let view: { workflowId: string; draft: WorkflowDraft } | null = null;
let timer: ReturnType<typeof setTimeout> | undefined;
const listeners = new Set<() => void>();

const instant = () =>
  window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function publish() {
  clearTimeout(timer);
  const workflowId = state?.workflowId;
  if (!state || !workflowId || dismissed === workflowId) view = null;
  else {
    const steps = new Map([...(state.before?.nodes ?? []), ...state.nodes]);
    const waiting = [...steps.keys()].filter((id) => !shown.has(id));
    if (waiting.length) {
      for (const id of instant() ? waiting : waiting.slice(0, 1)) shown.add(id);
      if (!instant() && waiting.length > 1)
        timer = setTimeout(publish, REVEAL_MS);
    }
    const edges = state.edges ?? state.before?.edges;
    view = {
      workflowId,
      draft: {
        nodes: [...steps.values()].filter((step) => shown.has(step.id)),
        remove: [
          ...new Set([...(state.before?.remove ?? []), ...state.remove]),
        ].filter((id) => !steps.has(id)),
        edges,
        writing: state.writing,
        done: state.done && waiting.length <= 1,
      },
    };
  }
  listeners.forEach((listener) => listener());
}

export function applyDraft(changes: DraftChanges) {
  if (state?.id !== changes.id) {
    const before = state && { ...state, before: null };
    // Two unfinished drafts in a row keep what both had.
    if (before && state?.before)
      before.nodes = new Map([...state.before.nodes, ...state.nodes]);
    state = {
      id: changes.id,
      version: 0,
      named: null,
      workflowId: before?.workflowId ?? null,
      nodes: new Map(),
      remove: [],
      writing: null,
      done: false,
      before,
    };
  } else if (changes.version <= state.version) return;
  const nodes = new Map(state.nodes);
  for (const node of changes.nodes) nodes.set(node.id, node);
  const named = changes.workflow_uuid ?? state.named;
  state = {
    ...state,
    version: changes.version,
    nodes,
    named,
    // A finished draft that names no workflow is a new one.
    workflowId: named ?? (changes.done ? null : state.workflowId),
    remove: changes.remove ?? state.remove,
    edges: changes.edges ?? state.edges,
    writing: changes.writing ?? null,
    done: changes.done,
    before: changes.done ? null : state.before,
  };
  if (changes.done) {
    const ids = new Set(nodes.keys());
    shown = new Set([...shown].filter((id) => ids.has(id)));
  }
  publish();
}

/** The draft was saved; it stays until the editor shows what was saved. */
export function holdDraft() {
  held = true;
}

export function releaseDraft() {
  if (!held) return;
  held = false;
  clearDraft();
}

export function clearDraft() {
  if (!state || held) return;
  state = null;
  dismissed = null;
  shown = new Set();
  publish();
}

/** Back to the saved workflow, until the assistant starts something new. */
export function dismissDraft(workflowId: string) {
  dismissed = workflowId;
  publish();
}

/** Whether the assistant is at work, so that what it drafts may still change. */
export function setDraftWorking(value: boolean) {
  if (working === value) return;
  working = value;
  listeners.forEach((listener) => listener());
}

/** The assistant is writing this workflow right now. */
export function useDraftWorking(workflowId: string): boolean {
  return useSyncExternalStore(
    subscribe,
    () => working && view?.workflowId === workflowId,
  );
}

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

/** The draft of this workflow being written or waiting to be confirmed. */
export function useWorkflowDraft(workflowId: string): WorkflowDraft | null {
  return useSyncExternalStore(subscribe, () =>
    view?.workflowId === workflowId ? view.draft : null,
  );
}
