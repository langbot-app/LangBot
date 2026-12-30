import type { KnowledgeBase } from '@/app/infra/entities/api';
import { createContext, useContext } from 'react';

// Lightweight entity item for sidebar display
export interface SidebarEntityItem {
  id: string;
  name: string;
  description?: string;
  emoji?: string;
  iconURL?: string;
  updatedAt?: string; // ISO timestamp for sorting by most recently edited
  // Knowledge bases
  supportsDocumentEditing?: boolean;
  retrievalMode?: KnowledgeBase['retrieval_mode'];
  initialized?: boolean;
  engineName?: string;
  // Bot-specific fields
  enabled?: boolean;
  platform?: string;
  chatId?: string;
  // Include disabled and conditional routes when reporting shared edits.
  replyIds?: string[];
  // Route targets include disabled and conditional rules, not just direct replies.
  processorIds?: string[];
  incoming?: import('../../bots/bound-processors').IncomingBindings;
  eventPatterns?: string[];
  legacyAdapter?: boolean;
  // MCP-specific fields
  runtimeStatus?: 'connecting' | 'connected' | 'error';
  // Plugin-specific fields
  pendingConfirmation?: boolean;
  installSource?: string;
  installInfo?: Record<string, unknown>;
  hasUpdate?: boolean;
  debug?: boolean;
  // Set when this item appears in the unified extensions list
  extensionType?: 'plugin' | 'mcp' | 'skill';
  // Agent-specific: distinguishes Agent processors from Pipelines
  kind?:
    'agent' | 'pipeline' | 'event_processor' | 'command_processor' | 'workflow';
}

// Plugin page registered by a plugin
export interface PluginPageItem {
  id: string; // "author/name/pageId"
  name: string; // display label
  pluginAuthor: string;
  pluginName: string;
  pluginLabel: string; // human-readable plugin display name
  pluginIconURL: string; // plugin icon URL
  pageId: string;
  path: string; // asset path (HTML file)
}

// Entity lists and refresh functions exposed via context
export interface SidebarDataContextValue {
  bots: SidebarEntityItem[];
  pipelines: SidebarEntityItem[];
  knowledgeBases: SidebarEntityItem[];
  plugins: SidebarEntityItem[];
  pluginCount: number;
  mcpServers: SidebarEntityItem[];
  skills: SidebarEntityItem[];
  pluginPages: PluginPageItem[];
  quotaDataLoaded: boolean;
  listStatus: Record<
    'bots' | 'pipelines' | 'knowledgeBases',
    'loading' | 'ready' | 'error'
  >;
  refreshBots: () => Promise<void>;
  refreshPipelines: () => Promise<void>;
  refreshKnowledgeBases: () => Promise<void>;
  refreshPlugins: () => Promise<void>;
  refreshMCPServers: () => Promise<void>;
  refreshSkills: () => Promise<void>;
  refreshAll: () => Promise<void>;
  // Breadcrumb: entity name shown when viewing a detail page
  detailEntityName: string | null;
  setDetailEntityName: (name: string | null) => void;
  // Whether the extensions list is grouped by type (shared between page and sidebar)
  extensionsGroupByType: boolean;
  setExtensionsGroupByType: (enabled: boolean) => void;
  // Whether the Agent list is grouped by kind (Agent vs Pipeline)
  agentsGroupByKind: boolean;
  setAgentsGroupByKind: (enabled: boolean) => void;
}

export const SidebarDataContext = createContext<SidebarDataContextValue | null>(
  null,
);

export function useSidebarData(): SidebarDataContextValue {
  const ctx = useContext(SidebarDataContext);
  if (!ctx) {
    throw new Error('useSidebarData must be used within a SidebarDataProvider');
  }
  return ctx;
}
