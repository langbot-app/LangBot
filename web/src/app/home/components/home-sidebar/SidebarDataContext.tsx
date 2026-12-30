import { boundProcessorIds } from '@/app/home/bots/bound-processors';
import { singleChatId } from '@/app/home/bots/chat-readiness';
import type { SidebarDataContextValue } from './sidebarDataStore';
import React, { useState, useEffect, useCallback, useRef } from 'react';
import { acquirePluginIcon } from '@/app/infra/hooks/useInstalledPluginIcon';
import {
  backendClient,
  getCloudServiceClientSync,
  useCurrentWorkspace,
} from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { isNewerVersion } from '@/app/utils/versionCompare';

// Keep the context identity independent of provider dependencies during HMR.
import {
  SidebarDataContext,
  type SidebarEntityItem,
  type PluginPageItem,
} from './sidebarDataStore';
export { useSidebarData } from './sidebarDataStore';
export type {
  SidebarEntityItem,
  PluginPageItem,
  SidebarDataContextValue,
} from './sidebarDataStore';
import { installableVersion } from '@/app/infra/entities/plugin';

export function SidebarDataProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [bots, setBots] = useState<SidebarEntityItem[]>([]);
  const [pipelines, setPipelines] = useState<SidebarEntityItem[]>([]);
  const [knowledgeBases, setKnowledgeBases] = useState<SidebarEntityItem[]>([]);
  const [plugins, setPlugins] = useState<SidebarEntityItem[]>([]);
  const [pluginCount, setPluginCount] = useState(0);
  const [mcpServers, setMCPServers] = useState<SidebarEntityItem[]>([]);
  const [skills, setSkills] = useState<SidebarEntityItem[]>([]);
  const [pluginPages, setPluginPages] = useState<PluginPageItem[]>([]);
  const [listStatus, setListStatus] = useState<
    SidebarDataContextValue['listStatus']
  >({
    bots: 'loading',
    pipelines: 'loading',
    knowledgeBases: 'loading',
  });
  const [quotaDataLoaded, setQuotaDataLoaded] = useState(false);
  const refreshRequestIds = useRef({
    bots: 0,
    pipelines: 0,
    knowledgeBases: 0,
    plugins: 0,
    mcpServers: 0,
    skills: 0,
  });
  const quotaResourceLoaded = useRef({
    bots: false,
    pipelines: false,
    knowledgeBases: false,
    plugins: false,
    mcpServers: false,
    skills: false,
  });
  const setQuotaResourceLoaded = useCallback(
    (resource: keyof typeof quotaResourceLoaded.current, loaded: boolean) => {
      if (
        resource === 'bots' ||
        resource === 'pipelines' ||
        resource === 'knowledgeBases'
      ) {
        setListStatus((previous) => ({
          ...previous,
          [resource]: loaded ? 'ready' : 'error',
        }));
      }
      quotaResourceLoaded.current[resource] = loaded;
      setQuotaDataLoaded(
        Object.values(quotaResourceLoaded.current).every(Boolean),
      );
    },
    [],
  );
  const [detailEntityName, setDetailEntityName] = useState<string | null>(null);
  const [extensionsGroupByType, setExtensionsGroupByTypeState] =
    useState<boolean>(() => {
      if (typeof window === 'undefined') return false;
      return localStorage.getItem('extensions_group_by_type') === 'true';
    });
  const setExtensionsGroupByType = useCallback((enabled: boolean) => {
    setExtensionsGroupByTypeState(enabled);
    try {
      localStorage.setItem('extensions_group_by_type', String(enabled));
    } catch {
      // ignore
    }
  }, []);

  const [agentsGroupByKind, setAgentsGroupByKindState] = useState<boolean>(
    () => {
      if (typeof window === 'undefined') return false;
      return localStorage.getItem('agents_group_by_kind') === 'true';
    },
  );
  const setAgentsGroupByKind = useCallback((enabled: boolean) => {
    setAgentsGroupByKindState(enabled);
    try {
      localStorage.setItem('agents_group_by_kind', String(enabled));
    } catch {
      // ignore
    }
  }, []);

  const refreshBots = useCallback(async () => {
    const requestId = ++refreshRequestIds.current.bots;
    try {
      const [resp, adaptersResp] = await Promise.all([
        backendClient.getBots(),
        backendClient.getAdapters().catch(() => ({ adapters: [] })),
      ]);
      if (requestId !== refreshRequestIds.current.bots) return;
      setQuotaResourceLoaded('bots', true);
      const adapters = new Map(adaptersResp.adapters.map((a) => [a.name, a]));
      setBots(
        resp.bots.map((bot) => {
          const adapter = adapters.get(bot.adapter);
          return {
            id: bot.uuid || '',
            name: bot.name,
            description: bot.description,
            iconURL: backendClient.getAdapterIconURL(bot.adapter),
            updatedAt: bot.updated_at,
            enabled: bot.enable ?? true,
            legacyAdapter: !!adapter?.spec.legacy,
            platform: adapter?.label
              ? extractI18nObject(adapter.label)
              : bot.adapter,
            chatId: singleChatId(bot.event_bindings),
            processorIds: boundProcessorIds(bot),
            incoming: {
              event_bindings: bot.event_bindings,
              command_settings: bot.command_settings,
              plugin_processors: bot.plugin_processors,
            },
            replyIds: (bot.event_bindings ?? [])
              .filter((b) => b.target_type === 'pipeline')
              .map((b) => b.target_uuid),
          };
        }),
      );
    } catch (error) {
      if (requestId !== refreshRequestIds.current.bots) return;
      setQuotaResourceLoaded('bots', false);
      console.error('Failed to fetch bots for sidebar:', error);
    }
  }, [setQuotaResourceLoaded]);

  const refreshPipelines = useCallback(async () => {
    const requestId = ++refreshRequestIds.current.pipelines;
    try {
      const [resp, workflowResp] = await Promise.all([
        backendClient.getAgents(),
        backendClient.getWorkflows(),
      ]);
      if (requestId !== refreshRequestIds.current.pipelines) return;
      setQuotaResourceLoaded('pipelines', true);
      setPipelines(
        [
          ...resp.agents,
          ...workflowResp.workflows.map((workflow) => ({
            ...workflow,
            kind: 'workflow' as const,
          })),
        ].map((p) => ({
          id: p.uuid || '',
          name: p.name,
          description: p.description ?? undefined,
          emoji: p.emoji ?? undefined,
          updatedAt: p.updated_at,
          kind: p.kind,
          eventPatterns:
            p.kind === 'workflow' && 'event_patterns' in p
              ? p.event_patterns
              : (('supported_event_patterns' in p
                  ? p.supported_event_patterns
                  : undefined) ??
                ('capability' in p
                  ? p.capability?.supported_event_patterns
                  : undefined)),
        })),
      );
    } catch (error) {
      if (requestId !== refreshRequestIds.current.pipelines) return;
      setQuotaResourceLoaded('pipelines', false);
      console.error('Failed to fetch agents for sidebar:', error);
    }
  }, [setQuotaResourceLoaded]);

  const refreshKnowledgeBases = useCallback(async () => {
    const requestId = ++refreshRequestIds.current.knowledgeBases;
    try {
      const resp = await backendClient.getKnowledgeBases();
      if (requestId !== refreshRequestIds.current.knowledgeBases) return;
      setQuotaResourceLoaded('knowledgeBases', true);
      setKnowledgeBases(
        resp.bases.map((kb) => ({
          id: kb.uuid || '',
          name: kb.name,
          description: kb.description,
          emoji: kb.emoji,
          initialized: kb.initialized,
          retrievalMode: kb.retrieval_mode,
          engineName: kb.knowledge_engine?.name
            ? extractI18nObject(kb.knowledge_engine.name)
            : undefined,
          updatedAt: kb.updated_at,
          supportsDocumentEditing:
            kb.initialized === true &&
            kb.knowledge_engine_plugin_id === 'langbot-team/LangRAG' &&
            ['full_text', 'hybrid'].includes(kb.retrieval_mode ?? ''),
        })),
      );
    } catch (error) {
      if (requestId !== refreshRequestIds.current.knowledgeBases) return;
      setQuotaResourceLoaded('knowledgeBases', false);
      console.error('Failed to fetch knowledge bases for sidebar:', error);
    }
  }, [setQuotaResourceLoaded]);

  const workspaceUuid = useCurrentWorkspace()?.workspace.uuid;
  const iconHandles = useRef<ReturnType<typeof acquirePluginIcon>[]>([]);
  useEffect(() => {
    const requests = refreshRequestIds.current;
    return () => {
      requests.plugins++;
      iconHandles.current.forEach((icon) => icon.release());
      iconHandles.current = [];
    };
  }, [workspaceUuid]);

  const refreshPlugins = useCallback(async () => {
    const requestId = ++refreshRequestIds.current.plugins;
    try {
      const [pluginsResp, marketplacePlugins] = await Promise.all([
        backendClient.getPlugins(),
        getCloudServiceClientSync()
          .getAllMarketplacePlugins()
          .catch(() => []),
      ]);
      if (requestId !== refreshRequestIds.current.plugins) return;
      setQuotaResourceLoaded('plugins', true);
      setPluginCount(pluginsResp.plugins?.length ?? 0);

      // Build marketplace version lookup: "author/name" -> newest release
      // compatible with this Core (latest_version on older Space).
      const marketplaceVersions = new Map<string, string>();
      for (const mp of marketplacePlugins) {
        const candidate = installableVersion(mp);
        if (candidate) {
          marketplaceVersions.set(`${mp.author}/${mp.name}`, candidate);
        }
      }

      // Deduplicate plugins by composite key (prefer debug over installed)
      const pluginMap = new Map<string, SidebarEntityItem>();
      const handles = pluginsResp.plugins.map((plugin) => {
        const meta = plugin.manifest.manifest.metadata;
        return acquirePluginIcon(
          workspaceUuid,
          meta.author ?? '',
          meta.name,
          (plugin.debug ? 'debug:' : '') + (meta.version ?? ''),
        );
      });
      const urls = await Promise.all(handles.map((icon) => icon.request));
      if (requestId !== refreshRequestIds.current.plugins) {
        handles.forEach((icon) => icon.release());
        return;
      }
      iconHandles.current.forEach((icon) => icon.release());
      iconHandles.current = handles;
      for (const [index, plugin] of pluginsResp.plugins.entries()) {
        const meta = plugin.manifest.manifest.metadata;
        const author = meta.author ?? '';
        const name = meta.name;
        const compositeKey = `${author}/${name}`;
        const installedVersion = meta.version ?? '';

        let hasUpdate = false;
        if (plugin.install_source === 'marketplace') {
          const latestVersion = marketplaceVersions.get(compositeKey);
          if (latestVersion) {
            hasUpdate = isNewerVersion(latestVersion, installedVersion);
          }
        }

        const item: SidebarEntityItem = {
          id: compositeKey,
          name: extractI18nObject(meta.label),
          iconURL: urls[index] || '',
          pendingConfirmation: plugin.permission_status?.pending_confirmation,
          installSource: plugin.install_source,
          installInfo: plugin.install_info,
          hasUpdate,
          debug: plugin.debug,
        };

        // If duplicate, prefer debug version
        if (!pluginMap.has(compositeKey) || plugin.debug) {
          pluginMap.set(compositeKey, item);
        }
      }
      const pluginItems = Array.from(pluginMap.values()).sort((a, b) => {
        const aDebug = Boolean(a.debug);
        const bDebug = Boolean(b.debug);
        if (aDebug !== bDebug) return aDebug ? -1 : 1;
        return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
      });
      setPlugins(pluginItems);

      // Extract plugin pages from spec.pages (deduplicate by id)
      const pages: PluginPageItem[] = [];
      const seenPageIds = new Set<string>();
      for (const plugin of pluginsResp.plugins) {
        const meta = plugin.manifest.manifest.metadata;
        const author = meta.author ?? '';
        const name = meta.name;
        const label = meta.label ? extractI18nObject(meta.label) : name;
        const spec = plugin.manifest.manifest.spec;
        if (spec?.pages && Array.isArray(spec.pages)) {
          for (const page of spec.pages) {
            const pageId = `${author}/${name}/${page.id}`;
            if (page.id && page.path && !seenPageIds.has(pageId)) {
              seenPageIds.add(pageId);
              pages.push({
                id: pageId,
                name: page.label ? extractI18nObject(page.label) : page.id,
                pluginAuthor: author,
                pluginName: name,
                pluginLabel: label,
                pluginIconURL:
                  pluginMap.get(`${author}/${name}`)?.iconURL || '',
                pageId: page.id,
                path: page.path,
              });
            }
          }
        }
      }
      setPluginPages(pages);
    } catch (error) {
      if (requestId !== refreshRequestIds.current.plugins) return;
      setQuotaResourceLoaded('plugins', false);
      console.error('Failed to fetch plugins for sidebar:', error);
    }
  }, [setQuotaResourceLoaded, workspaceUuid]);

  const refreshMCPServers = useCallback(async () => {
    const requestId = ++refreshRequestIds.current.mcpServers;
    try {
      const resp = await backendClient.getMCPServers();
      if (requestId !== refreshRequestIds.current.mcpServers) return;
      setQuotaResourceLoaded('mcpServers', true);
      setMCPServers(
        resp.servers.map((server) => ({
          id: server.name, // Keep __ for API calls
          name: server.name.replace(/__/g, '/'), // Display with / for readability
          enabled: server.enable,
          runtimeStatus: server.runtime_info?.status,
        })),
      );
    } catch (error) {
      if (requestId !== refreshRequestIds.current.mcpServers) return;
      setQuotaResourceLoaded('mcpServers', false);
      console.error('Failed to fetch MCP servers for sidebar:', error);
    }
  }, [setQuotaResourceLoaded]);

  const refreshSkills = useCallback(async () => {
    const requestId = ++refreshRequestIds.current.skills;
    try {
      const resp = await backendClient.getSkills();
      if (requestId !== refreshRequestIds.current.skills) return;
      setQuotaResourceLoaded('skills', true);
      setSkills(
        resp.skills.map((skill) => ({
          id: skill.name,
          name: skill.display_name || skill.name,
          description: skill.description,
          updatedAt: skill.updated_at,
        })),
      );
    } catch (error) {
      if (requestId !== refreshRequestIds.current.skills) return;
      setQuotaResourceLoaded('skills', false);
      console.error('Failed to fetch skills for sidebar:', error);
    }
  }, [setQuotaResourceLoaded]);

  const refreshAll = useCallback(async () => {
    quotaResourceLoaded.current = {
      bots: false,
      pipelines: false,
      knowledgeBases: false,
      plugins: false,
      mcpServers: false,
      skills: false,
    };
    setQuotaDataLoaded(false);
    await Promise.all([
      refreshBots(),
      refreshPipelines(),
      refreshKnowledgeBases(),
      refreshPlugins(),
      refreshMCPServers(),
      refreshSkills(),
    ]);
  }, [
    refreshBots,
    refreshPipelines,
    refreshKnowledgeBases,
    refreshPlugins,
    refreshMCPServers,
    refreshSkills,
  ]);

  // Fetch all entity lists on mount
  useEffect(() => {
    refreshAll();
  }, [refreshAll]);

  return (
    <SidebarDataContext.Provider
      value={{
        bots,
        pipelines,
        knowledgeBases,
        plugins,
        pluginCount,
        mcpServers,
        skills,
        pluginPages,
        quotaDataLoaded,
        listStatus,
        refreshBots,
        refreshPipelines,
        refreshKnowledgeBases,
        refreshPlugins,
        refreshMCPServers,
        refreshSkills,
        refreshAll,
        detailEntityName,
        setDetailEntityName,
        extensionsGroupByType,
        setExtensionsGroupByType,
        agentsGroupByKind,
        setAgentsGroupByKind,
      }}
    >
      {children}
    </SidebarDataContext.Provider>
  );
}
