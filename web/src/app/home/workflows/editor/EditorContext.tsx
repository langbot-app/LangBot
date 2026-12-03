import { createContext, useContext } from 'react';
import type { PipelineConfigTab } from '@/app/infra/entities/pipeline';
import type { AdapterCapabilities } from '../lib/platform';
import type {
  Agent,
  AgentPlatformTool,
  ASRModel,
  KnowledgeBase,
  LLMModel,
  PluginTool,
  TTSModel,
  WorkflowGraph,
  WorkflowOperation,
  WorkflowIssue,
  WorkflowStepRun,
  WorkflowSummary,
} from '@/app/infra/entities/api';

export interface EditorResources {
  models: LLMModel[];
  ttsModels: TTSModel[];
  asrModels: ASRModel[];
  knowledgeBases: KnowledgeBase[];
  processors: Agent[];
  workflows: WorkflowSummary[];
  bots: { uuid: string; name: string; adapter: string }[];
  /** Capabilities of each platform adapter, by adapter name. */
  adapters: Record<string, AdapterCapabilities>;
  /** Event and platform actions shared with Agents. */
  platformTools: AgentPlatformTool[];
  /** Tools of plugins, MCP servers and LangBot itself. */
  tools: PluginTool[];
  /** LangBot's own operations a step may use. */
  operations: WorkflowOperation[];
  /** How Agents can run, and what each way asks for. */
  runners: PipelineConfigTab | null;
  /** Step types the server can run; others are hidden from the picker. */
  availableTypes: Set<string> | null;
}

export const EMPTY_RESOURCES: EditorResources = {
  tools: [],
  operations: [],
  runners: null,
  models: [],
  ttsModels: [],
  asrModels: [],
  knowledgeBases: [],
  processors: [],
  workflows: [],
  bots: [],
  adapters: {},
  platformTools: [],
  availableTypes: null,
};

export interface EditorState {
  workflowId: string;
  /** Starts hold the triggers; the server derives the trigger list on save. */
  graph: WorkflowGraph;
  /** Edits sharing a `typing` key in quick succession undo as one. */
  setGraph: (
    update: (graph: WorkflowGraph) => WorkflowGraph,
    typing?: string,
  ) => void;
  undo: () => void;
  redo: () => void;
  canUndo: boolean;
  canRedo: boolean;
  selected: string | null;
  select: (id: string | null) => void;
  detailsOpen: boolean;
  toggleDetails: (open: boolean) => void;
  openTest: () => void;
  issues: WorkflowIssue[];
  /** Step runs of the latest test run, by step id. */
  lastRun: Record<string, WorkflowStepRun>;
  resources: EditorResources;
  readOnly: boolean;
  /** Set while a draft of the assistant is shown instead of the workflow. */
  /** Changes when the whole workflow should be shown. */
  fitKey: number;
  /** Show the whole workflow, e.g. after a template replaced it. */
  refit?: () => void;
  preview?: {
    /** The assistant is still writing; nothing can be done here. */
    locked: boolean;
    writing: string | null;
    changed: Set<string>;
    done: boolean;
    /** Changes a workflow that has steps already. */
    update: boolean;
  };
  /** The editor is narrow: panes open below the canvas. */
  compact: boolean;
  /** Too low to show a pane and the canvas at once. */
  short: boolean;
  timezone: string;
  setTimezone: (timezone: string) => void;
}

export const EditorContext = createContext<EditorState | null>(null);

export function useEditor(): EditorState {
  const value = useContext(EditorContext);
  if (!value) throw new Error('useEditor must be used inside the editor');
  return value;
}
