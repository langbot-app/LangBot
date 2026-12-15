import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  BellRing,
  Box,
  HardDrive,
  History,
  KeyRound,
  MessagesSquare,
  Plug,
  Settings,
  SlidersHorizontal,
  Sparkles,
  UsersRound,
} from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import {
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarProvider,
} from '@/components/ui/sidebar';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import AccountSettingsPanel from '@/app/home/components/account-settings-dialog/AccountSettingsPanel';
import ApiIntegrationPanel from '@/app/home/components/api-integration-dialog/ApiIntegrationPanel';
import ModelsPanel from '@/app/home/components/models-dialog/ModelsPanel';
import StorageAnalysisPanel from '@/app/home/components/storage-analysis-dialog/StorageAnalysisPanel';
import WorkspaceSettingsPanel from '@/app/home/components/workspace-settings/WorkspaceSettingsPanel';
import WorkspaceMembersPanel from '@/app/home/components/workspace-settings/WorkspaceMembersPanel';
import ExecutionEnvironmentPanel from '@/app/home/components/workspace-settings/ExecutionEnvironmentPanel';
import AssistantSettingsPanel from '@/app/home/components/workspace-settings/AssistantSettingsPanel';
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
};

interface SettingsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  section: SettingsSection;
  onSectionChange: (section: SettingsSection) => void;
}

export interface SettingsNavItem {
  id: SettingsSection;
  label: string;
  title: string;
  description: string;
  icon: React.ReactNode;
  group: 'workspace' | 'personal';
}

/**
 * The settings sections the current member may open, in display order:
 * Workspace sections first, then Personal. The dialog navigation and the
 * account menu both read this, so they always list the same entries.
 */
export function useSettingsNavItems() {
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const allNavItems: SettingsNavItem[] = [
    {
      id: 'workspace',
      label: t('settingsDialog.nav.general'),
      title: t('workspaceSettings.general.title'),
      description: t('workspaceSettings.general.description'),
      icon: <SlidersHorizontal className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'members',
      label: t('settingsDialog.nav.members'),
      title: t('workspaceSettings.members.title'),
      description: t('workspaceSettings.members.description'),
      icon: <UsersRound className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'executionEnvironment',
      label: t('settingsDialog.nav.sandbox'),
      title: t('workspaceSettings.sandbox.title'),
      description: t('workspaceSettings.sandbox.description'),
      icon: <Box className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'assistant',
      label: t('settingsDialog.nav.assistant'),
      title: t('workspaceSettings.assistant.title'),
      description: t('workspaceSettings.assistant.description'),
      icon: <MessagesSquare className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'services',
      label: t('settingsDialog.nav.services'),
      title: t('workspaceSettings.services.title'),
      description: t('workspaceSettings.services.description'),
      icon: <Plug className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'models',
      label: t('settingsDialog.nav.models'),
      title: t('models.title'),
      description: t('models.description'),
      icon: <Sparkles className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'apiIntegration',
      label: t('settingsDialog.nav.api'),
      title: t('common.apiIntegration'),
      description: t('common.apiIntegrationDescription'),
      icon: <KeyRound className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'alerts',
      label: t('settingsDialog.nav.alerts'),
      title: t('alerts.title'),
      description: t('alerts.description'),
      icon: <BellRing className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'storageAnalysis',
      label: t('settingsDialog.nav.storage'),
      title: t('storageAnalysis.title'),
      description: t('storageAnalysis.description'),
      icon: <HardDrive className="size-4" />,
      group: 'workspace',
    },
    {
      id: 'account',
      label: t('settingsDialog.nav.account'),
      title: t('account.settings'),
      description: t('account.settingsDescription'),
      icon: <Settings className="size-4" />,
      group: 'personal',
    },
    {
      id: 'operationTrace',
      label: t('settingsDialog.nav.operationTrace'),
      title: t('operationTrace.title'),
      description: t('operationTrace.description'),
      icon: <History className="size-4" />,
      group: 'workspace',
    },
  ];
  const permissions = currentWorkspace?.permissions ?? [];
  const canManageApiKeys = permissions.includes('api_key.manage');
  const canViewAudit = permissions.includes('audit.view');
  const canViewStorageAnalysis =
    currentWorkspace?.workspace.source !== 'cloud_projection' && canViewAudit;
  // Operation traceability is an audit surface: it is limited to the roles
  // that also hold the audit permission (owner / admin).
  const canViewOperationTrace = canViewAudit;
  const navItems = allNavItems.filter((item) => {
    if (item.id === 'apiIntegration') {
      return canManageApiKeys;
    }
    if (item.id === 'storageAnalysis') {
      return canViewStorageAnalysis;
    }
    if (item.id === 'operationTrace') {
      return canViewOperationTrace;
    }
    if (item.id === 'alerts') {
      return canViewAudit;
    }
    return true;
  });
  const ordered = [
    ...navItems.filter((item) => item.group === 'workspace'),
    ...navItems.filter((item) => item.group === 'personal'),
  ];
  return {
    navItems: ordered,
    canManageApiKeys,
    canViewStorageAnalysis,
    canViewOperationTrace,
    canViewAudit,
  };
}

export default function SettingsDialog({
  open,
  onOpenChange,
  section,
  onSectionChange,
}: SettingsDialogProps) {
  const { t } = useTranslation();
  // A nested modal (e.g. the provider form) can request that we ignore
  // outer-close until it is dismissed.
  const [blocking, setBlocking] = useState(false);

  // Only the Models panel can raise a blocking nested modal. When we navigate
  // away from it (or close the dialog) the panel unmounts without resetting,
  // so clear the flag here to avoid getting stuck unable to close.
  useEffect(() => {
    if (section !== 'models' || !open) {
      setBlocking(false);
    }
  }, [section, open]);

  const {
    navItems,
    canManageApiKeys,
    canViewStorageAnalysis,
    canViewOperationTrace,
    canViewAudit,
  } = useSettingsNavItems();

  useEffect(() => {
    const forbiddenSection =
      (section === 'apiIntegration' && !canManageApiKeys) ||
      (section === 'storageAnalysis' && !canViewStorageAnalysis) ||
      (section === 'operationTrace' && !canViewOperationTrace) ||
      (section === 'alerts' && !canViewAudit);
    if (open && forbiddenSection) {
      onSectionChange('workspace');
    }
  }, [
    canManageApiKeys,
    canViewStorageAnalysis,
    canViewOperationTrace,
    canViewAudit,
    open,
    section,
    onSectionChange,
  ]);

  const activeItem = navItems.find((item) => item.id === section);
  const activeLabel = activeItem?.title ?? t('settingsDialog.title');

  return (
    <Dialog
      open={open}
      onOpenChange={(newOpen) => {
        if (!newOpen && blocking) return;
        onOpenChange(newOpen);
      }}
    >
      <DialogContent
        // Opening on a section must not ring the first nav entry as if it were chosen.
        onOpenAutoFocus={(event) => event.preventDefault()}
        className="flex h-[80dvh] max-h-[800px] min-h-0 flex-col gap-0 overflow-hidden p-0 outline-none sm:max-w-[52rem] [&>button:last-child]:z-20"
        // Fixed height so switching sections never resizes the dialog; each
        // panel scrolls its own content internally.
      >
        <DialogTitle className="sr-only">
          {t('settingsDialog.title')}
        </DialogTitle>
        <DialogDescription className="sr-only">{activeLabel}</DialogDescription>

        {/* Override the SidebarProvider wrapper's default h-svh so the two
            columns fill the dialog's fixed height instead of the viewport. */}
        <SidebarProvider className="!min-h-0 flex-1 overflow-hidden">
          <Sidebar
            collapsible="none"
            className="hidden h-full w-44 shrink-0 border-r md:flex"
          >
            <SidebarContent>
              <SidebarGroup>
                <div className="px-2 py-3 text-sm font-semibold">
                  {t('settingsDialog.title')}
                </div>
              </SidebarGroup>
              {(['workspace', 'personal'] as const).map((group) => (
                <SidebarGroup key={group} className="pt-0">
                  <SidebarGroupLabel>
                    {t(`settingsDialog.groups.${group}`)}
                  </SidebarGroupLabel>
                  <SidebarGroupContent>
                    <SidebarMenu>
                      {navItems
                        .filter((item) => item.group === group)
                        .map((item) => (
                          <SidebarMenuItem key={item.id}>
                            <SidebarMenuButton
                              isActive={section === item.id}
                              onClick={() => onSectionChange(item.id)}
                            >
                              {item.icon}
                              <span>{item.label}</span>
                            </SidebarMenuButton>
                          </SidebarMenuItem>
                        ))}
                    </SidebarMenu>
                  </SidebarGroupContent>
                </SidebarGroup>
              ))}
            </SidebarContent>
          </Sidebar>

          <main className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
            {/* Mobile section switcher (sidebar is hidden on small screens) */}
            <div className="shrink-0 border-b md:hidden">
              {/* Stops short of the dialog's close X instead of scrolling under it. */}
              <div className="mr-10 flex items-center gap-1 overflow-x-auto py-2 pl-3">
                {[
                  ...navItems.filter((item) => item.group === 'workspace'),
                  ...navItems.filter((item) => item.group === 'personal'),
                ].map((item) => (
                  <Button
                    key={item.id}
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={() => onSectionChange(item.id)}
                    className={cn(
                      'shrink-0 gap-1.5 px-3 font-normal',
                      section === item.id
                        ? 'bg-sidebar-accent text-sidebar-accent-foreground'
                        : 'text-muted-foreground',
                    )}
                  >
                    {item.icon}
                    <span>{item.label}</span>
                  </Button>
                ))}
              </div>
            </div>

            {/* Unified section header (shared across all tabs). The extra
                right padding keeps the title clear of the dialog's close X. */}
            <div className="flex shrink-0 flex-col gap-0.5 border-b px-6 py-4 pr-12">
              <h2 className="flex items-center gap-2 text-base font-semibold">
                {activeItem?.icon}
                {activeItem?.title}
              </h2>
              {activeItem?.description && (
                <p className="text-sm text-muted-foreground">
                  {activeItem.description}
                </p>
              )}
            </div>

            <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
              {section === 'workspace' && (
                <WorkspaceSettingsPanel
                  active={open && section === 'workspace'}
                />
              )}
              {section === 'members' && (
                <WorkspaceMembersPanel active={open && section === 'members'} />
              )}
              {section === 'executionEnvironment' && (
                <ExecutionEnvironmentPanel
                  active={open && section === 'executionEnvironment'}
                />
              )}
              {section === 'assistant' && (
                <AssistantSettingsPanel
                  active={open && section === 'assistant'}
                />
              )}
              {section === 'services' && (
                <ServicesPanel active={open && section === 'services'} />
              )}
              {section === 'operationTrace' && canViewOperationTrace && (
                <OperationTracePanel
                  active={open && section === 'operationTrace'}
                />
              )}
              {section === 'models' && (
                <ModelsPanel
                  active={open && section === 'models'}
                  onBlockingChange={setBlocking}
                />
              )}
              {section === 'apiIntegration' && (
                <ApiIntegrationPanel
                  active={open && section === 'apiIntegration'}
                />
              )}
              {section === 'alerts' && canViewAudit && (
                <AlertsPanel active={open && section === 'alerts'} />
              )}
              {section === 'storageAnalysis' && canViewStorageAnalysis && (
                <StorageAnalysisPanel
                  active={open && section === 'storageAnalysis'}
                />
              )}
              {section === 'account' && (
                <AccountSettingsPanel active={open && section === 'account'} />
              )}
            </div>
          </main>
        </SidebarProvider>
      </DialogContent>
    </Dialog>
  );
}
