import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Bot,
  BookMarked,
  CalendarClock,
  Server,
  Sparkles,
  Store,
  Workflow,
} from 'lucide-react';
import { useCurrentWorkspace } from '@/app/infra/http';
import {
  type WorkspaceQuotaItem,
  useWorkspaceQuotaStatus,
} from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';

export interface CreateOption {
  id:
    'bot' | 'agent' | 'knowledge' | 'schedule' | 'extension' | 'mcp' | 'skill';
  /** Primary objects get large tiles; extension kinds get a compact row. */
  tier: 'primary' | 'extension';
  label: string;
  icon: ReactNode;
  route: string;
  quota?: WorkspaceQuotaItem;
}

/**
 * Everything the sidebar "New" button can create, in display order. Each
 * entry routes to the page the matching sidebar "+" already opens, so there
 * is a single creation flow per object type.
 */
export function useCreateOptions(): {
  canCreate: boolean;
  options: CreateOption[];
} {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const quota = useWorkspaceQuotaStatus();
  const canCreate = workspace?.permissions.includes('resource.manage') ?? false;
  const iconClass = 'size-4';

  const options: CreateOption[] = [
    {
      id: 'bot',
      tier: 'primary',
      label: t('bots.title'),
      icon: <Bot className={iconClass} />,
      route: '/home/bots?id=new',
      quota: quota.bots,
    },
    {
      id: 'agent',
      tier: 'primary',
      label: t('agents.title'),
      icon: <Workflow className={iconClass} />,
      route: '/home/agents?id=new',
      quota: quota.processors,
    },
    {
      id: 'knowledge',
      tier: 'primary',
      label: t('knowledge.title'),
      icon: <BookMarked className={iconClass} />,
      route: '/home/knowledge?id=new',
      quota: quota.knowledgeBases,
    },
    {
      id: 'schedule',
      tier: 'primary',
      label: t('schedules.title'),
      icon: <CalendarClock className={iconClass} />,
      route: '/home/schedules?action=create',
    },
    {
      id: 'extension',
      tier: 'extension',
      label: t('sidebar.createPlugin'),
      icon: <Store className={iconClass} />,
      route: '/home/add-extension',
      quota: quota.extensions,
    },
    {
      id: 'mcp',
      tier: 'extension',
      label: t('mcp.title'),
      icon: <Server className={iconClass} />,
      route: '/home/mcp?id=new',
      quota: quota.extensions,
    },
    {
      id: 'skill',
      tier: 'extension',
      label: t('skills.title'),
      icon: <Sparkles className={iconClass} />,
      route: '/home/skills?action=create',
      quota: quota.extensions,
    },
  ];

  return { canCreate, options: canCreate ? options : [] };
}
