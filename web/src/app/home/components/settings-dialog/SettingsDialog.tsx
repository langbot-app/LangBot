import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ActivityLogIcon,
  ArchiveIcon,
  BellIcon,
  CodeIcon,
  CubeIcon,
  DashboardIcon,
  GearIcon,
  InfoCircledIcon,
  LayersIcon,
  MixerHorizontalIcon,
  PersonIcon,
  CounterClockwiseClockIcon,
  MagicWandIcon,
  ChatBubbleIcon,
} from '@radix-ui/react-icons';
import { UsersRound, Plug } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Tabs, TabsContent } from '@/components/ui/tabs';
import { SettingsTabsList } from './panel-layout';
import {
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarProvider,
  SidebarSeparator,
} from '@/components/ui/sidebar';
import SupportLangBotPanel from './SupportLangBotPanel';
import AccountSettingsPanel from '@/app/home/components/account-settings-dialog/AccountSettingsPanel';
import ApiIntegrationPanel from '@/app/home/components/api-integration-dialog/ApiIntegrationPanel';
import ModelsPanel from '@/app/home/components/models-dialog/ModelsPanel';
import StorageAnalysisPanel from '@/app/home/components/storage-analysis-dialog/StorageAnalysisPanel';
import WorkspaceSettingsPanel from '@/app/home/components/workspace-settings/WorkspaceSettingsPanel';
import WorkspaceMembersPanel from '@/app/home/components/workspace-settings/WorkspaceMembersPanel';
import ExecutionEnvironmentPanel from '@/app/home/components/workspace-settings/ExecutionEnvironmentPanel';

import ServicesPanel from '@/app/home/components/workspace-settings/ServicesPanel';
import AlertsPanel from '@/app/home/components/alerts/AlertsPanel';
import OperationTracePanel from '@/app/home/components/workspace-settings/OperationTracePanel';
import { useCurrentWorkspace } from '@/app/infra/http';

// The set of settings sections shown in the unified dialog. The string values
// are also reused as the ?action= query param suffix so deep links keep working.
export type SettingsSection =
  | 'workspace'
  | 'members'
  | 'executionEnvironment'
  | 'assistant'
  | 'services'
  | 'operationTrace'
  | 'alerts'
  | 'account'
  | 'supportLangBot'
  | 'apiIntegration'
  | 'models'
  | 'storageAnalysis';

// Map between a section id and its ?action= query value, so existing deep links
// (showAccountSettings, showApiIntegrationSettings, showModelSettings,
// showStorageAnalysis) continue to resolve to the right section.
export const SETTINGS_ACTION_BY_SECTION: Record<SettingsSection, string> = {
  workspace: 'showWorkspaceSettings',
  members: 'showWorkspaceMembers',
  executionEnvironment: 'showExecutionEnvironmentSettings',
  assistant: 'showAssistantSettings',
  services: 'showServiceSettings',
  operationTrace: 'showOperationTrace',
  alerts: 'showAlerts',
  account: 'showAccountSettings',
  supportLangBot: 'showSupportLangBot',
  apiIntegration: 'showApiIntegrationSettings',
  models: 'showModelSettings',
  storageAnalysis: 'showStorageAnalysis',
};

export const SETTINGS_SECTION_BY_ACTION: Record<string, SettingsSection> = {
  ...Object.fromEntries(
    Object.entries(SETTINGS_ACTION_BY_SECTION).map(([section, action]) => [
      action,
      section as SettingsSection,
    ]),
  ),
  // Earlier name of the execution environment link.
  showWorkspaceSandbox: 'executionEnvironment',
  showAboutLangBot: 'supportLangBot',
};

interface SettingsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  section: SettingsSection;
  onSectionChange: (section: SettingsSection) => void;
  onShowUpdate?: () => void;
}

// Keep the individual destinations searchable even when several share one view.
export function useSettingsNavItems() {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const permissions = workspace?.permissions ?? [];
  const canViewAudit = permissions.includes('audit.view');
  const sections = [
    {
      id: 'workspace',
      label: t('settingsDialog.nav.general'),
      title: t('workspaceSettings.general.title'),
      description: t('workspaceSettings.general.description'),
      icon: <MixerHorizontalIcon />,
    },
    {
      id: 'members',
      label: t('settingsDialog.nav.members'),
      title: t('workspaceSettings.members.title'),
      description: t('workspaceSettings.members.description'),
      icon: <UsersRound />,
    },
    {
      id: 'assistant',
      label: t('assistantRecords.label'),
      title: t('workspaceSettings.assistant.title'),
      description: t('workspaceSettings.assistant.description'),
      icon: <ChatBubbleIcon />,
      allowed: permissions.includes('resource.view'),
    },
    {
      id: 'models',
      label: t('settingsDialog.nav.models'),
      title: t('models.title'),
      description: t('models.description'),
      icon: <MagicWandIcon />,
    },
    {
      id: 'services',
      label: t('settingsDialog.nav.services'),
      title: t('workspaceSettings.services.title'),
      description: t('workspaceSettings.services.description'),
      icon: <Plug />,
    },
    {
      id: 'executionEnvironment',
      label: t('settingsDialog.nav.sandbox'),
      title: t('workspaceSettings.sandbox.title'),
      description: t('workspaceSettings.sandbox.description'),
      icon: <CubeIcon />,
    },
    {
      id: 'apiIntegration',
      label: t('common.apiIntegration'),
      title: t('common.apiIntegration'),
      description: t('common.apiIntegrationDescription'),
      icon: <CodeIcon />,
      allowed: permissions.includes('api_key.manage'),
    },
    {
      id: 'alerts',
      label: t('settingsDialog.nav.alerts'),
      title: t('alerts.title'),
      description: t('alerts.description'),
      icon: <BellIcon />,
      allowed: canViewAudit,
    },
    {
      id: 'operationTrace',
      label: t('settingsDialog.nav.operationTrace'),
      title: t('operationTrace.title'),
      description: t('operationTrace.description'),
      icon: <CounterClockwiseClockIcon />,
      allowed: canViewAudit,
    },
    {
      id: 'storageAnalysis',
      label: t('settingsDialog.nav.storage'),
      title: t('storageAnalysis.title'),
      description: t('storageAnalysis.description'),
      icon: <ArchiveIcon />,
      allowed:
        canViewAudit && workspace?.workspace.source !== 'cloud_projection',
    },
    {
      id: 'account',
      label: t('settingsDialog.nav.account'),
      title: t('account.settings'),
      description: t('account.settingsDescription'),
      icon: <PersonIcon />,
    },
    {
      id: 'supportLangBot',
      label: t('supportLangBot.about'),
      title: t('supportLangBot.about'),
      description: [
        t('supportLangBot.title'),
        t('supportLangBot.description'),
      ].join(' '),
      icon: <InfoCircledIcon />,
    },
  ] as const;
  const navItems = sections.filter(
    (item) => !('allowed' in item) || item.allowed,
  );
  function category(
    ids: SettingsSection[],
    label?: string,
    icon?: React.ReactNode,
  ) {
    const items = navItems.filter((item) => ids.includes(item.id));
    const [first] = items;
    if (!first) return [];
    return [
      {
        id: first.id,
        label: label ?? first.label,
        icon: icon ?? first.icon,
        items,
      },
    ];
  }
  const categories = [
    ...category(
      ['workspace', 'members'],
      t('settingsDialog.groups.workspace'),
      <DashboardIcon />,
    ),
    ...category(
      ['models', 'services', 'executionEnvironment'],
      t('settingsDialog.modelsAndServices'),
      <LayersIcon />,
    ),
    ...category(['apiIntegration']),
    ...category(
      ['alerts', 'operationTrace', 'storageAnalysis'],
      t('settingsDialog.operations'),
      <ActivityLogIcon />,
    ),
    ...category(['account']),
    ...category(['supportLangBot']),
  ];
  return { navItems, categories };
}

export default function SettingsDialog({
  open,
  onOpenChange,
  section,
  onSectionChange,
  onShowUpdate,
}: SettingsDialogProps) {
  const { t } = useTranslation();
  const [blocking, setBlocking] = useState(false);
  const { categories, navItems } = useSettingsNavItems();
  const selected = navItems.find((item) => item.id === section);
  const allowed = Boolean(selected);
  // Assistant retention is now part of General. Its old URL scrolls to the control.
  const tab = section === 'assistant' ? 'workspace' : section;
  const category = categories.find((group) =>
    group.items.some((item) => item.id === tab),
  );

  useEffect(() => {
    if (section !== 'models' || !open) setBlocking(false);
    if (open && !allowed) onSectionChange('workspace');
  }, [open, section, allowed, onSectionChange]);

  const panel = selected && (
    <>
      {tab === 'workspace' && (
        <WorkspaceSettingsPanel
          active={open}
          focusAssistant={section === 'assistant'}
        />
      )}
      {tab === 'members' && <WorkspaceMembersPanel active={open} />}
      {tab === 'models' && (
        <ModelsPanel active={open} onBlockingChange={setBlocking} />
      )}
      {tab === 'services' && <ServicesPanel active={open} />}
      {tab === 'executionEnvironment' && (
        <ExecutionEnvironmentPanel active={open} />
      )}
      {tab === 'apiIntegration' && <ApiIntegrationPanel active={open} />}
      {tab === 'alerts' && <AlertsPanel active={open} />}
      {tab === 'operationTrace' && <OperationTracePanel active={open} />}
      {tab === 'storageAnalysis' && <StorageAnalysisPanel active={open} />}
      {tab === 'account' && <AccountSettingsPanel active={open} />}
      {tab === 'supportLangBot' && (
        <SupportLangBotPanel onShowUpdate={onShowUpdate} />
      )}
    </>
  );

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next || !blocking) onOpenChange(next);
      }}
    >
      <DialogContent
        onOpenAutoFocus={(event) => event.preventDefault()}
        className="flex h-[80dvh] max-h-[800px] min-h-0 flex-col gap-0 overflow-hidden p-0 outline-none sm:max-w-[54rem] [&>button:last-child]:z-20"
      >
        <DialogTitle className="sr-only">
          {t('settingsDialog.title')}
        </DialogTitle>
        <DialogDescription className="sr-only">
          {selected?.title}
        </DialogDescription>
        <SidebarProvider className="h-full min-h-0 flex-1">
          <Sidebar
            collapsible="none"
            className="hidden w-48 shrink-0 border-r md:flex"
          >
            <SidebarHeader className="px-4 py-5">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <GearIcon className="size-4" />
                {t('settingsDialog.title')}
              </div>
            </SidebarHeader>
            <SidebarContent
              className="gap-2 [scrollbar-gutter:auto]"
              role="navigation"
              aria-label={t('settingsDialog.title')}
            >
              <SidebarGroup className="pt-0">
                <SidebarMenu>
                  {categories.map((group) => (
                    <SidebarMenuItem key={group.id}>
                      {group.id === 'account' && (
                        <SidebarSeparator className="mx-0 my-2" />
                      )}
                      <SidebarMenuButton
                        isActive={category === group}
                        aria-current={category === group ? 'page' : undefined}
                        onClick={() => onSectionChange(group.id)}
                        className="h-auto min-h-10 rounded-(--lb-radius-button) px-3 tracking-tight data-[active=true]:bg-(--lb-selection) data-[active=true]:text-(--lb-link)"
                      >
                        {group.icon}
                        {group.label}
                      </SidebarMenuButton>
                    </SidebarMenuItem>
                  ))}
                </SidebarMenu>
              </SidebarGroup>
            </SidebarContent>
          </Sidebar>

          {category && (
            <main className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
              <div className="shrink-0 border-b px-3 py-2 pr-11 md:hidden">
                <Select
                  value={category.id}
                  onValueChange={(value) =>
                    onSectionChange(value as SettingsSection)
                  }
                >
                  <SelectTrigger
                    aria-label={t('settingsDialog.title')}
                    className="w-full"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {categories.map((group) => (
                      <SelectItem key={group.id} value={group.id}>
                        <span className="flex items-center gap-2 [&_svg]:size-4">
                          {group.icon}
                          {group.label}
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              {category.items.length > 1 ? (
                <Tabs
                  activationMode="manual"
                  className="min-h-0 flex-1 gap-0"
                  value={tab}
                  onValueChange={(value) =>
                    onSectionChange(value as SettingsSection)
                  }
                >
                  <h2 className="sr-only">{selected?.title}</h2>
                  <div className="shrink-0 border-b px-3 py-2.5 sm:pl-6 md:pr-12">
                    <SettingsTabsList
                      label={category.label}
                      items={category.items}
                    />
                  </div>
                  <TabsContent
                    key={tab}
                    value={tab}
                    className="flex min-h-0 flex-col overflow-hidden"
                  >
                    {panel}
                  </TabsContent>
                </Tabs>
              ) : (
                <>
                  <h2
                    className={
                      category.id === 'apiIntegration' ||
                      category.id === 'supportLangBot'
                        ? 'sr-only'
                        : 'hidden shrink-0 items-center gap-2 border-b px-6 py-4 pr-12 text-base font-semibold md:flex [&_svg]:size-4'
                    }
                  >
                    {category.icon}
                    {selected?.title}
                  </h2>
                  {panel}
                </>
              )}
            </main>
          )}
        </SidebarProvider>
      </DialogContent>
    </Dialog>
  );
}
