import { useCheckExtensionQuota } from '@/app/home/components/workspace-quota/useCheckExtensionQuota';
import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import EntityLoadState from '@/components/EntityLoadState';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import ShareMCPDialog from '@/app/home/components/space-share/ShareMCPDialog';
import { useState, useEffect, useCallback, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { AssistantAction } from '../components/assistant/AssistantAction';
import {
  ExtensionHeading,
  ExtensionDelete,
  useExtensionTab,
} from '../plugins/components/extension-detail';
import { Badge } from '@/components/ui/badge';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import MCPForm from '@/app/home/mcp/components/mcp-form/MCPForm';
import type { MCPFormHandle } from '@/app/home/mcp/components/mcp-form/MCPForm';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useTranslation } from 'react-i18next';
import { KeyRound, Server, Share2 } from 'lucide-react';
import { toast } from 'sonner';
import { useCurrentWorkspace } from '@/app/infra/http';
import { useWorkspaceQuotaStatus } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';

type MCPRuntimeState = 'connected' | 'connecting' | 'error';
type MCPConnectionState =
  'connected' | 'connecting' | 'error' | 'disabled' | 'disconnected';

export default function MCPDetailContent({ id }: { id: string }) {
  const isCreateMode = id === 'new';
  const navigate = useNavigate();
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const canManage =
    currentWorkspace?.permissions.includes('resource.manage') ?? false;
  const { refreshMCPServers, mcpServers, setDetailEntityName } =
    useSidebarData();
  const { extensions: extensionQuota } = useWorkspaceQuotaStatus();
  const checkExtensionsLimit = useCheckExtensionQuota(extensionQuota);
  const server = mcpServers.find((s) => s.id === id);
  const displayName = (server?.name ?? id).replace(/__/g, '/');

  // Set breadcrumb entity name
  useEffect(() => {
    if (isCreateMode) {
      setDetailEntityName(t('mcp.createServer'));
    } else {
      setDetailEntityName(displayName);
    }
    return () => setDetailEntityName(null);
  }, [displayName, isCreateMode, setDetailEntityName, t]);

  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);

  // Track whether the form has unsaved changes
  const [formDirty, setFormDirty] = useState(false);
  useUnsavedChanges(formDirty);
  // True when the form picked stdio mode but Box is disabled/unreachable —
  // saving would create a server that can never start, so block it.
  const [saveBlockedByBox, setSaveBlockedByBox] = useState(false);

  // Ref to MCPForm for triggering test from header
  const formRef = useRef<MCPFormHandle>(null);
  const [mcpTesting, setMcpTesting] = useState(false);

  // Enable state managed here so the header switch works
  const [serverEnabled, setServerEnabled] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [enableLoaded, setEnableLoaded] = useState(false);
  const [serverMode, setServerMode] = useState('');
  const [pendingInputs, setPendingInputs] = useState<string[]>([]);
  const { tab, select } = useExtensionTab(
    pendingInputs.length ? 'config' : 'tools',
  );
  const [showShare, setShowShare] = useState(false);
  const [detailRuntimeStatus, setDetailRuntimeStatus] =
    useState<MCPRuntimeState | null>(null);

  const runtimeStatus = detailRuntimeStatus ?? server?.runtimeStatus;

  const currentConnectionState: MCPConnectionState =
    (enableLoaded ? serverEnabled : server?.enabled) === false
      ? 'disabled'
      : runtimeStatus === 'connected' ||
          runtimeStatus === 'connecting' ||
          runtimeStatus === 'error'
        ? runtimeStatus
        : 'disconnected';

  const connectionStatusLabel: Record<MCPConnectionState, string> = {
    connected: t('mcp.statusConnected'),
    connecting: t('mcp.connecting'),
    error: t('mcp.statusError'),
    disabled: t('mcp.statusDisabled'),
    disconnected: t('mcp.statusDisconnected'),
  };

  const connectionStatusClassName: Record<MCPConnectionState, string> = {
    connected:
      'border-green-200 bg-green-50 text-green-700 dark:border-green-900/70 dark:bg-green-950/40 dark:text-green-300',
    connecting:
      'border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-900/70 dark:bg-amber-950/40 dark:text-amber-300',
    error:
      'border-red-200 bg-red-50 text-red-700 dark:border-red-900/70 dark:bg-red-950/40 dark:text-red-300',
    disabled: 'border-muted-foreground/20 bg-muted text-muted-foreground',
    disconnected: 'border-muted-foreground/20 bg-muted text-muted-foreground',
  };

  const connectionDotClassName: Record<MCPConnectionState, string> = {
    connected: 'bg-green-500',
    connecting: 'bg-amber-500',
    error: 'bg-red-500',
    disabled: 'bg-muted-foreground/50',
    disconnected: 'bg-muted-foreground/50',
  };

  // Fetch server enable state
  useEffect(() => {
    if (!isCreateMode) {
      setDetailRuntimeStatus(null);
      setLoadFailed(false);
      httpClient
        .getMCPServer(id)
        .then((res) => {
          const server = res.server ?? res;
          setServerEnabled(server.enable ?? true);
          setDetailRuntimeStatus(server.runtime_info?.status ?? null);
          setServerMode(String(server.mode ?? ''));
          setPendingInputs(server.unfilled_inputs ?? []);
          setEnableLoaded(true);
        })
        .catch(() => setLoadFailed(true));
    }
  }, [id, isCreateMode, loadAttempt]);

  const handleEnableToggle = useCallback(
    async (checked: boolean) => {
      const prev = serverEnabled;
      setServerEnabled(checked);
      try {
        await httpClient.toggleMCPServer(id, checked);
        refreshMCPServers();
      } catch {
        setServerEnabled(prev);
        toast.error(t('mcp.modifyFailed'));
      }
    },
    [id, serverEnabled, refreshMCPServers, t],
  );

  function handleFormSubmit() {
    // Re-sync enable state after form save
    httpClient.getMCPServer(id).then((res) => {
      const server = res.server ?? res;
      setServerEnabled(server.enable ?? true);
      setPendingInputs(server.unfilled_inputs ?? []);
    });
    refreshMCPServers();
  }

  function handleServerDeleted() {
    refreshMCPServers();
    navigate('/home/extensions', { replace: true });
  }

  function handleNewServerCreated(serverName: string) {
    refreshMCPServers();
    navigate(`/home/mcp?id=${encodeURIComponent(serverName)}`);
  }

  const handlePersistedTestComplete = useCallback(async () => {
    await refreshMCPServers();
  }, [refreshMCPServers]);

  function confirmDelete() {
    httpClient
      .deleteMCPServer(id)
      .then(() => {
        setShowDeleteConfirm(false);
        toast.success(t('mcp.deleteSuccess'));
        handleServerDeleted();
      })
      .catch((err) => {
        toast.error(t('mcp.deleteFailed') + (err.msg || ''));
      });
  }

  if (isCreateMode) {
    return (
      <fieldset className="contents" disabled={!canManage}>
        <MCPForm
          layout="split"
          onCancel={() => navigate('/home/add-extension')}
          beforeCreate={checkExtensionsLimit}
          onFormSubmit={handleFormSubmit}
          onNewServerCreated={handleNewServerCreated}
        />
      </fieldset>
    );
  }

  const editActions = (
    <ExtensionDelete
      title={t('mcp.deleteMCPAction')}
      hint={t('mcp.deleteMCPHint')}
      onDelete={() => setShowDeleteConfirm(true)}
    />
  );

  // ==================== Edit Mode ====================
  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!enableLoaded) return <EntityLoadState />;

  return (
    <>
      <div className="@container mx-auto h-full min-w-0 w-full max-w-[1104px] overflow-y-auto overscroll-contain">
        <div className="flex min-h-full min-w-0 flex-col px-1 pt-3 pb-6 @lg:px-5 @lg:pt-6">
          <ExtensionHeading
            title={displayName}
            type={t('mcp.title')}
            icon={Server}
            metadata={
              <>
                <Badge
                  variant="outline"
                  className={`gap-1.5 ${connectionStatusClassName[currentConnectionState]}`}
                >
                  <span
                    className={`size-1.5 rounded-full ${connectionDotClassName[currentConnectionState]}`}
                  />
                  {connectionStatusLabel[currentConnectionState]}
                </Badge>
                {enableLoaded && canManage && (
                  <Switch
                    id="mcp-enable-switch"
                    aria-label={t('common.enable')}
                    checked={serverEnabled}
                    onCheckedChange={handleEnableToggle}
                  />
                )}
              </>
            }
            actions={
              canManage && (
                <>
                  {!formDirty && (
                    <AssistantAction
                      task={
                        currentConnectionState === 'error'
                          ? 'diagnose'
                          : 'configure'
                      }
                    />
                  )}
                  {['remote', 'http', 'sse'].includes(serverMode) && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => setShowShare(true)}
                      title={
                        detailRuntimeStatus === 'connected'
                          ? undefined
                          : t('spaceShare.mcpNeedsConnection')
                      }
                    >
                      <Share2 />
                      {t('spaceShare.shareToSpace')}
                    </Button>
                  )}
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      select('tools');
                      formRef.current?.testMcp();
                    }}
                    disabled={mcpTesting}
                  >
                    {t('common.test')}
                  </Button>
                  {formDirty && (
                    <Button
                      type="submit"
                      size="sm"
                      form="mcp-form"
                      disabled={saveBlockedByBox}
                    >
                      {t('common.save')}
                    </Button>
                  )}
                </>
              )
            }
          />
          {pendingInputs.length > 0 && (
            <Alert className="mb-3">
              <KeyRound className="size-4" />
              <AlertTitle>{t('spaceShare.mcpFillInputsTitle')}</AlertTitle>
              <AlertDescription>
                {t('spaceShare.mcpFillInputs', {
                  names: pendingInputs.map((n) => '${' + n + '}').join(', '),
                })}
              </AlertDescription>
            </Alert>
          )}
          {showShare && (
            <ShareMCPDialog
              open={showShare}
              onOpenChange={setShowShare}
              serverName={id}
              description={''}
            />
          )}
          <div className="min-w-0 flex-1">
            <MCPForm
              ref={formRef}
              initServerName={id}
              layout="split"
              readOnly={!canManage}
              activeTab={tab}
              onTabChange={select}
              sideFooter={canManage ? editActions : undefined}
              onFormSubmit={handleFormSubmit}
              onNewServerCreated={handleNewServerCreated}
              onDirtyChange={setFormDirty}
              onTestingChange={setMcpTesting}
              onSaveBlockedChange={setSaveBlockedByBox}
              onRuntimeInfoChange={(runtimeInfo) =>
                setDetailRuntimeStatus(runtimeInfo?.status ?? null)
              }
              onPersistedTestComplete={handlePersistedTestComplete}
            />
          </div>
        </div>
      </div>

      {/* Delete confirmation dialog */}
      <Dialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('mcp.confirmDeleteTitle')}</DialogTitle>
            <DialogDescription className="sr-only">
              {t('mcp.confirmDeleteServer')}
            </DialogDescription>
          </DialogHeader>
          <div className="py-4">{t('mcp.confirmDeleteServer')}</div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowDeleteConfirm(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button variant="destructive" onClick={confirmDelete}>
              {t('common.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
