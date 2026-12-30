import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { httpClient } from '@/app/infra/http/HttpClient';
import type { WorkspaceQuotaItem } from './useWorkspaceQuotaStatus';

// Marketplace, MCP and Skill creation consume the same extension allowance.
// A different tab can fill the last slot while the user edits a draft.
export function useCheckExtensionQuota(extensionQuota: WorkspaceQuotaItem) {
  const { t } = useTranslation();
  return async function checkExtensionsLimit(
    reportError: (message: string) => void = toast.error,
  ): Promise<boolean> {
    if (extensionQuota.loading) {
      reportError(t('limitation.quotaCheckFailed'));
      return false;
    }
    const maxExtensions = extensionQuota.max;
    if (maxExtensions < 0) return true;
    try {
      const [pluginsResp, mcpResp, skillsResp] = await Promise.all([
        httpClient.getPlugins(),
        httpClient.getMCPServers(),
        httpClient.getSkills(),
      ]);
      const total =
        (pluginsResp.plugins?.length ?? 0) +
        (mcpResp.servers?.length ?? 0) +
        (skillsResp.skills?.length ?? 0);
      if (total >= maxExtensions) {
        reportError(
          t('limitation.maxExtensionsReached', { max: maxExtensions }),
        );
        return false;
      }
    } catch {
      reportError(t('limitation.quotaCheckFailed'));
      return false;
    }
    return true;
  };
}
