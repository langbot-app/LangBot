import { useCurrentWorkspace } from '@/app/infra/http';
import { systemInfo } from '@/app/infra/http/HttpClient';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';

export interface WorkspaceQuotaItem {
  count: number;
  max: number;
  reached: boolean;
  loading: boolean;
  disabled: boolean;
}

export interface WorkspaceQuotaStatus {
  bots: WorkspaceQuotaItem;
  pipelines: WorkspaceQuotaItem;
  workflows: WorkspaceQuotaItem;
  knowledgeBases: WorkspaceQuotaItem;
  extensions: WorkspaceQuotaItem;
  botsReached: boolean;
  pipelinesReached: boolean;
  knowledgeBasesReached: boolean;
  extensionsReached: boolean;
}

function quotaItem(
  count: number,
  max: number | undefined,
  loaded: boolean,
): WorkspaceQuotaItem {
  const normalizedMax = typeof max === 'number' ? max : -1;
  const reached = loaded && normalizedMax >= 0 && count >= normalizedMax;
  return {
    count,
    max: normalizedMax,
    reached,
    loading: !loaded,
    disabled: !loaded || reached,
  };
}

export function useWorkspaceQuotaStatus(): WorkspaceQuotaStatus {
  const {
    bots,
    pipelines,
    knowledgeBases,
    pluginCount,
    mcpServers,
    skills,
    quotaDataLoaded,
  } = useSidebarData();
  const currentWorkspace = useCurrentWorkspace();
  const cloud = currentWorkspace?.workspace.source === 'cloud_projection';
  const limitation = cloud
    ? currentWorkspace.limitation
    : systemInfo.limitation;
  const loaded = quotaDataLoaded && (!cloud || limitation != null);

  const botQuota = quotaItem(bots.length, limitation?.max_bots, loaded);
  // Cloud plans sell one processor quota (pipelines.max) shared by pipelines
  // and workflows; self-hosted instances keep separate limits.
  const pipelineQuota = cloud
    ? quotaItem(pipelines.length, limitation?.max_pipelines, loaded)
    : quotaItem(
        pipelines.filter((item) => item.kind !== 'workflow').length,
        limitation?.max_pipelines,
        loaded,
      );
  const workflowQuota = cloud
    ? pipelineQuota
    : quotaItem(
        pipelines.filter((item) => item.kind === 'workflow').length,
        limitation?.max_workflows,
        loaded,
      );
  const knowledgeBaseQuota = quotaItem(
    knowledgeBases.length,
    limitation?.max_knowledge_bases,
    loaded,
  );
  const extensionQuota = quotaItem(
    pluginCount + mcpServers.length + skills.length,
    limitation?.max_extensions,
    loaded,
  );

  return {
    bots: botQuota,
    pipelines: pipelineQuota,
    workflows: workflowQuota,
    knowledgeBases: knowledgeBaseQuota,
    extensions: extensionQuota,
    botsReached: botQuota.disabled,
    pipelinesReached: pipelineQuota.disabled,
    knowledgeBasesReached: knowledgeBaseQuota.disabled,
    extensionsReached: extensionQuota.disabled,
  };
}
