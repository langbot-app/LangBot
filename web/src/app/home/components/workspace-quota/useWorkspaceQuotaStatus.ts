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
  /** Generic entry points that let the user choose either kind. */
  processors: WorkspaceQuotaItem;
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
    listStatus,
  } = useSidebarData();
  const currentWorkspace = useCurrentWorkspace();
  const cloud = currentWorkspace?.workspace.source === 'cloud_projection';
  const limitation = cloud
    ? currentWorkspace.limitation
    : systemInfo.limitation;
  // Keep creation available if an unrelated list (e.g. the extension market) is offline.
  const limitsReady = !cloud || limitation != null;
  const loaded = quotaDataLoaded && limitsReady;

  const botQuota = quotaItem(
    bots.length,
    limitation?.max_bots,
    limitsReady && listStatus.bots === 'ready',
  );
  // Cloud plans sell one processor quota (pipelines.max) shared by pipelines
  // and workflows; self-hosted instances keep separate limits.
  const pipelineQuota = cloud
    ? quotaItem(
        pipelines.length,
        limitation?.max_pipelines,
        limitsReady && listStatus.pipelines === 'ready',
      )
    : quotaItem(
        pipelines.filter((item) => item.kind !== 'workflow').length,
        limitation?.max_pipelines,
        limitsReady && listStatus.pipelines === 'ready',
      );
  const workflowQuota = cloud
    ? pipelineQuota
    : quotaItem(
        pipelines.filter((item) => item.kind === 'workflow').length,
        limitation?.max_workflows,
        limitsReady && listStatus.pipelines === 'ready',
      );
  // One pool may exceed a recently reduced limit. Its excess must never
  // consume the remaining capacity of the other pool.
  const processorQuota = cloud
    ? pipelineQuota
    : {
        count: pipelines.length,
        max:
          pipelineQuota.max < 0 || workflowQuota.max < 0
            ? -1
            : pipelineQuota.max + workflowQuota.max,
        reached: pipelineQuota.reached && workflowQuota.reached,
        loading: pipelineQuota.loading || workflowQuota.loading,
        disabled: pipelineQuota.disabled && workflowQuota.disabled,
      };
  const knowledgeBaseQuota = quotaItem(
    knowledgeBases.length,
    limitation?.max_knowledge_bases,
    limitsReady && listStatus.knowledgeBases === 'ready',
  );
  const extensionQuota = quotaItem(
    pluginCount + mcpServers.length + skills.length,
    limitation?.max_extensions,
    loaded,
  );

  return {
    bots: botQuota,
    processors: processorQuota,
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
