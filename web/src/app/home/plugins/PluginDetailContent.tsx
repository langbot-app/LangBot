import EntityLoadState from '@/components/EntityLoadState';
import PluginPermissions from './components/PluginPermissions';
import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import PluginForm from '@/app/home/plugins/components/plugin-installed/plugin-form/PluginForm';
import PluginReadme from '@/app/home/plugins/components/plugin-installed/plugin-readme/PluginReadme';
import PluginLogs from '@/app/home/plugins/components/plugin-installed/plugin-logs/PluginLogs';
import PluginComponentList from '@/app/home/plugins/components/plugin-installed/PluginComponentList';
import PluginWebhooks from '@/app/home/plugins/components/plugin-installed/PluginWebhooks';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useTranslation } from 'react-i18next';
import { Tabs, TabsContent } from '@/components/ui/tabs';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { httpClient } from '@/app/infra/http/HttpClient';
import { installableVersion, Plugin } from '@/app/infra/entities/plugin';
import { PluginCompatibilityWarning } from '@/app/home/plugins/components/plugin-compatibility/PluginCompatibilityNotice';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { useAsyncTask, AsyncTaskStatus } from '@/hooks/useAsyncTask';
import {
  ArrowUp,
  Bug,
  Loader2,
  Puzzle,
  ShieldAlert,
  Upload,
} from 'lucide-react';
import {
  ExtensionDelete,
  ExtensionHeading,
  ExtensionTabs,
  PluginRuntimeStatus,
  useExtensionTab,
} from './components/extension-detail';
import { AssistantAction } from '../components/assistant/AssistantAction';
import { getCloudServiceClient, useCurrentWorkspace } from '@/app/infra/http';
import { isNewerVersion } from '@/app/utils/versionCompare';
import {
  pluginTaskKey,
  usePluginInstallTasks,
} from '@/app/home/plugins/components/plugin-install-task';
import PluginSpaceUploadDialog from './components/plugin-installed/PluginSpaceUploadDialog';
import { PluginTombstonedPanel } from './components/plugin-tombstone';
import { toast } from 'sonner';

/**
 * Plugin detail page content.
 * The `id` prop is the composite key "author/name".
 */
/**
 * Settings and docs come from the running plugin. Until its permissions are
 * confirmed (or while it is starting) say so instead of a generic load error.
 */
function PluginNotReady({
  awaitingPermission,
  disabled,
  onReview,
}: {
  awaitingPermission: boolean;
  disabled: boolean;
  onReview: () => void;
}) {
  const { t } = useTranslation();
  return awaitingPermission ? (
    <div
      role="status"
      data-testid="plugin-awaiting-permission"
      className="flex flex-wrap items-center gap-3 rounded-(--lb-radius-card) bg-amber-500/10 p-4 text-sm"
    >
      <ShieldAlert className="mt-0.5 size-5 shrink-0 text-amber-600 dark:text-amber-400" />
      <p className="min-w-0 grow basis-48 leading-relaxed">
        {t('extensionUx.reviewHint')}
      </p>
      <Button type="button" size="sm" onClick={onReview}>
        {t('pluginPermissions.reviewLabel')}
      </Button>
    </div>
  ) : disabled ? (
    <p
      role="status"
      className="rounded-(--lb-radius-card) bg-muted p-4 text-sm text-muted-foreground"
    >
      {t('extensionUx.inactiveHint')}
    </p>
  ) : (
    <div
      role="status"
      className="flex items-center gap-2 rounded-lg bg-muted p-4 text-sm text-muted-foreground"
    >
      <Loader2 className="size-4 animate-spin" />
      {t('plugins.notReady.starting')}
    </div>
  );
}

export default function PluginDetailContent({ id }: { id: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const canManage =
    !!useCurrentWorkspace()?.permissions.includes('resource.manage');
  const { tab, select } = useExtensionTab('docs');
  const [configDirty, setConfigDirty] = useState(false);
  const [openedSettings, setOpenedSettings] = useState(tab === 'config');
  useEffect(() => {
    if (tab === 'config') setOpenedSettings(true);
  }, [tab]);
  const { plugins, setDetailEntityName, refreshPlugins } = useSidebarData();
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [pluginInfo, setPluginInfo] = useState<Plugin | null>(null);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [deleteData, setDeleteData] = useState(false);
  const [showSpaceUpload, setShowSpaceUpload] = useState(false);
  const [latestVersion, setLatestVersion] = useState<string | null>(null);
  const [showUpdateConfirm, setShowUpdateConfirm] = useState(false);
  const updateButton = useRef<HTMLButtonElement>(null);
  const [updateSubmitting, setUpdateSubmitting] = useState(false);
  // Bumped once a freshly confirmed plugin is running, so panels that load
  // their own data (settings form, readme, logs) fetch again.
  const [panelsKey, setPanelsKey] = useState(0);
  const {
    addTask,
    setSelectedTaskId,
    selectedTask,
    registerOnTaskComplete,
    unregisterOnTaskComplete,
  } = usePluginInstallTasks();

  // Parse "author/name" composite key
  const slashIndex = id.indexOf('/');
  const pluginAuthor = slashIndex >= 0 ? id.substring(0, slashIndex) : '';
  const pluginName = slashIndex >= 0 ? id.substring(slashIndex + 1) : id;

  const plugin = plugins.find((p) => p.id === id);
  // Same rule as the installed-plugin card menu: debug, local and GitHub
  // installs can be uploaded to the marketplace as-is.
  const canUploadToSpace =
    canManage &&
    !!plugin &&
    (plugin.debug ||
      plugin.installSource === 'local' ||
      plugin.installSource === 'github');
  const title =
    pluginInfo?.manifest.manifest.metadata.label &&
    extractI18nObject(pluginInfo.manifest.manifest.metadata.label)
      ? extractI18nObject(pluginInfo.manifest.manifest.metadata.label)
      : plugin?.name || `${pluginAuthor}/${pluginName}`;
  const description = pluginInfo?.manifest.manifest.metadata.description
    ? extractI18nObject(pluginInfo.manifest.manifest.metadata.description)
    : plugin?.description;

  const asyncTask = useAsyncTask({
    onSuccess: () => {
      toast.success(t('plugins.deleteSuccess'));
      setShowDeleteConfirm(false);
      void refreshPlugins();
      navigate('/home/extensions');
    },
  });

  // Set breadcrumb entity name
  useEffect(() => {
    setDetailEntityName(plugin?.name ?? `${pluginAuthor}/${pluginName}`);
    return () => setDetailEntityName(null);
  }, [plugin, pluginAuthor, pluginName, setDetailEntityName]);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setLoadFailed(false);
    // A refresh can land between a successful save and worker registration.
    // Poll only the enabled installation that is still starting. Never replay a write.
    const load = async (attempt: number) => {
      try {
        const { plugin: current } = await httpClient.getPlugin(
          pluginAuthor,
          pluginName,
        );
        if (cancelled) return;
        setPluginInfo(current);
        if (
          current.enabled &&
          current.status === 'unmounted' &&
          !current.permission_status?.pending_confirmation
        ) {
          if (attempt >= 20) {
            setLoadFailed(true);
            return;
          }
          timer = setTimeout(() => void load(attempt + 1), 1000);
        }
      } catch {
        if (!cancelled) setLoadFailed(true);
      }
    };
    void load(0);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [pluginAuthor, pluginName, loadAttempt]);

  const awaitingPermission = Boolean(
    pluginInfo?.permission_status?.pending_confirmation,
  );
  const hasLogSource =
    !!pluginInfo && !awaitingPermission && pluginInfo.status !== 'tombstoned';
  // Whether the runtime captures this plugin's output at all. Debug
  // (WebSocket) plugins and shared-worker slots have no per-plugin stderr,
  // so their logs tab would stay empty forever. `null` = runtime predates the
  // flag; fall back to hiding logs for debug plugins only.
  const [logsSupportedByRuntime, setLogsSupportedByRuntime] = useState<
    boolean | null
  >(null);
  useEffect(() => {
    let cancelled = false;
    setLogsSupportedByRuntime(null);
    if (!hasLogSource) return;
    httpClient
      .getPluginLogs(pluginAuthor, pluginName, 1)
      .then((res) => {
        if (!cancelled && typeof res.supported === 'boolean') {
          setLogsSupportedByRuntime(res.supported);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [pluginAuthor, pluginName, panelsKey, hasLogSource]);

  // Confirming permissions starts the plugin in the background; poll until it
  // is initialized instead of showing a half-loaded page until a manual refresh.
  async function reloadUntilMounted() {
    void refreshPlugins();
    for (let attempt = 0; attempt < 20; attempt += 1) {
      try {
        const { plugin: latest } = await httpClient.getPlugin(
          pluginAuthor,
          pluginName,
        );
        setPluginInfo(latest);
        if (
          latest.status === 'initialized' &&
          !latest.permission_status?.pending_confirmation
        )
          break;
      } catch {
        // Transient while the runtime restarts the plugin; keep polling.
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
    void refreshPlugins();
    setPanelsKey((key) => key + 1);
  }

  // Task-complete callbacks are registered once; read the latest closure.
  const reloadUntilMountedRef = useRef(reloadUntilMounted);
  reloadUntilMountedRef.current = reloadUntilMounted;

  const installedVersion = pluginInfo?.manifest.manifest.metadata.version ?? '';
  const installSource = pluginInfo?.install_source ?? plugin?.installSource;
  const isMarketplaceInstall =
    !pluginInfo?.debug && installSource === 'marketplace';
  const hasUpdate =
    isMarketplaceInstall &&
    !!latestVersion &&
    isNewerVersion(latestVersion, installedVersion);

  // Ask the marketplace for this plugin's latest version directly, so update
  // detection does not depend on the plugin appearing in a paged list.
  useEffect(() => {
    if (!isMarketplaceInstall) {
      setLatestVersion(null);
      return;
    }
    let cancelled = false;
    getCloudServiceClient()
      .then((client) => client.getPluginDetail(pluginAuthor, pluginName))
      .then((res) => {
        if (!cancelled)
          setLatestVersion(res.plugin ? installableVersion(res.plugin) : null);
      })
      .catch(() => {
        if (!cancelled) setLatestVersion(null);
      });
    return () => {
      cancelled = true;
    };
  }, [isMarketplaceInstall, pluginAuthor, pluginName, loadAttempt]);

  useEffect(() => {
    const onComplete = (
      taskId: number,
      success: boolean,
      error?: string,
      operation?: 'install' | 'upgrade' | 'restore',
    ) => {
      if (operation === 'restore') {
        // Restored plugins start in the background; reload once it is up.
        if (success) void reloadUntilMountedRef.current();
        return;
      }
      if (operation !== 'upgrade') return;
      if (success) {
        if (selectedTask?.taskId !== taskId)
          toast.success(t('plugins.updateSuccess'));
        void refreshPlugins();
        setLoadAttempt((attempt) => attempt + 1);
      } else if (selectedTask?.taskId !== taskId) {
        toast.error(t('plugins.updateError') + (error ?? ''));
      }
    };
    registerOnTaskComplete(onComplete);
    return () => unregisterOnTaskComplete(onComplete);
  }, [
    registerOnTaskComplete,
    unregisterOnTaskComplete,
    refreshPlugins,
    selectedTask?.taskId,
    t,
  ]);

  function executeUpdate() {
    setUpdateSubmitting(true);
    httpClient
      .upgradePlugin(pluginAuthor, pluginName)
      .then((res) => {
        addTask({
          taskId: res.task_id,
          pluginName: `${pluginAuthor}/${pluginName}`,
          source: 'marketplace',
          extensionType: 'plugin',
          operation: 'upgrade',
        });
        setSelectedTaskId(pluginTaskKey(res.task_id, 'marketplace', 'upgrade'));
        setShowUpdateConfirm(false);
      })
      .catch((error) => {
        toast.error(t('plugins.updateError') + error.message);
      })
      .finally(() => setUpdateSubmitting(false));
  }

  function handleFormSubmit(timeout?: number) {
    if (timeout) {
      setTimeout(() => {
        refreshPlugins();
      }, timeout);
    } else {
      refreshPlugins();
    }
  }

  function executeDelete() {
    httpClient
      .removePlugin(pluginAuthor, pluginName, deleteData)
      .then((res) => {
        asyncTask.startTask(res.task_id);
      })
      .catch((error) => {
        toast.error(t('plugins.deleteError') + error.message);
      });
  }

  const source =
    pluginInfo?.debug || plugin?.debug ? (
      <span className="inline-flex items-center gap-1 text-amber-700 dark:text-amber-400">
        <Bug className="size-3.5" />
        {t('plugins.debugging')}
      </span>
    ) : installSource === 'github' ? (
      t('plugins.fromGithub')
    ) : installSource === 'local' ? (
      t('plugins.fromLocal')
    ) : installSource === 'marketplace' ? (
      t('plugins.fromMarketplace')
    ) : null;
  const componentBadges = pluginInfo && (
    <PluginComponentList
      components={pluginInfo.components.reduce<Record<string, number>>(
        (acc, component) => {
          const kind = component.manifest.manifest.kind;
          acc[kind] = (acc[kind] ?? 0) + 1;
          return acc;
        },
        {},
      )}
      showComponentName
      showTitle={false}
      useBadge
      t={t}
    />
  );

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!pluginInfo) return <EntityLoadState />;
  // Only a plugin that is not loaded at all is "starting"; once mounted its
  // own panels report their state (runtime: unmounted → mounted → initialized).
  const tombstone =
    pluginInfo.status === 'tombstoned' ? (pluginInfo.tombstone ?? null) : null;
  const pluginReady =
    !tombstone && !awaitingPermission && pluginInfo.status !== 'unmounted';
  const logsSupported =
    hasLogSource && (logsSupportedByRuntime ?? !pluginInfo.debug);
  const tombstonePanel = tombstone && (
    <PluginTombstonedPanel
      author={pluginAuthor}
      name={pluginName}
      tombstone={tombstone}
    />
  );

  const hasWebhooks =
    pluginReady &&
    pluginInfo.components.some(
      (component) => component.manifest.manifest.kind === 'Webhook',
    );
  const tabs: [string, string][] = [
    ['docs', t('plugins.tabDocs')],
    ['config', t('bots.configuration')],
  ];
  if (hasWebhooks && !tombstone)
    tabs.push(['webhooks', t('pluginWebhooks.title')]);
  if (logsSupported) tabs.push(['logs', t('plugins.tabLogs')]);
  const deleteContent = (
    <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-md">
      <DialogHeader className="text-left">
        <DialogTitle>{t('plugins.deleteConfirm')}</DialogTitle>
        <DialogDescription className="wrap-anywhere">
          {asyncTask.status === AsyncTaskStatus.RUNNING
            ? t('plugins.deleting')
            : t('plugins.confirmDeletePlugin', {
                author: pluginAuthor,
                name: pluginName,
              })}
        </DialogDescription>
      </DialogHeader>
      {asyncTask.status === AsyncTaskStatus.WAIT_INPUT && (
        <div className="flex items-center space-x-2">
          <Checkbox
            id="delete-plugin-data"
            checked={deleteData}
            onCheckedChange={(checked) => setDeleteData(checked === true)}
          />
          <label
            htmlFor="delete-plugin-data"
            className="cursor-pointer text-sm font-medium leading-none peer-disabled:cursor-not-allowed peer-disabled:opacity-70"
          >
            {t('plugins.deleteDataCheckbox')}
          </label>
        </div>
      )}
      {asyncTask.status === AsyncTaskStatus.ERROR && (
        <div className="text-sm text-destructive">{asyncTask.error}</div>
      )}
      <DialogFooter className="flex-row flex-wrap justify-end">
        {asyncTask.status === AsyncTaskStatus.WAIT_INPUT && (
          <Button variant="outline" onClick={() => setShowDeleteConfirm(false)}>
            {t('common.cancel')}
          </Button>
        )}
        {asyncTask.status === AsyncTaskStatus.WAIT_INPUT && (
          <Button variant="destructive" onClick={executeDelete}>
            {t('common.confirmDelete')}
          </Button>
        )}
        {asyncTask.status === AsyncTaskStatus.RUNNING && (
          <Button variant="destructive" disabled>
            {t('plugins.deleting')}
          </Button>
        )}
        {asyncTask.status === AsyncTaskStatus.ERROR && (
          <Button
            variant="outline"
            onClick={() => {
              setShowDeleteConfirm(false);
              asyncTask.reset();
            }}
          >
            {t('plugins.close')}
          </Button>
        )}
      </DialogFooter>
    </DialogContent>
  );
  // Permission review is an expanded section of Documentation, not another tab.
  const active = tabs.some(([value]) => value === tab) ? tab : 'docs';

  return (
    <>
      <div className="@container mx-auto h-full min-w-0 w-full max-w-[1104px] overflow-y-auto overscroll-contain">
        <div className="flex min-h-full min-w-0 flex-col px-1 pt-3 pb-6 @lg:px-5 @lg:pt-6">
          <ExtensionHeading
            title={title}
            description={description}
            type={t('market.typePlugin')}
            icon={Puzzle}
            iconUrl={plugin?.iconURL}
            metadata={
              <>
                {installedVersion && (
                  <span
                    title={t('plugins.installedVersion', {
                      version: installedVersion,
                    })}
                  >
                    v{installedVersion}
                  </span>
                )}
                {source}
                {!awaitingPermission && !tombstone && (
                  <PluginRuntimeStatus
                    status={pluginInfo.status}
                    enabled={pluginInfo.enabled}
                  />
                )}
              </>
            }
            actions={
              <>
                {pluginReady && !configDirty && (
                  <AssistantAction task="configure" />
                )}
                {canUploadToSpace && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => setShowSpaceUpload(true)}
                  >
                    <Upload />
                    {t('plugins.spaceUpload.menuAction')}
                  </Button>
                )}
                {canManage && hasUpdate && !tombstone && (
                  <Button
                    type="button"
                    size="sm"
                    ref={updateButton}
                    onClick={() => setShowUpdateConfirm(true)}
                  >
                    <ArrowUp />
                    {t('plugins.updateToVersion', { version: latestVersion })}
                  </Button>
                )}
              </>
            }
          />
          <PluginCompatibilityWarning
            compatibility={pluginInfo.compatibility}
            context="installed"
            className="mb-4"
          />
          <Tabs
            value={active}
            onValueChange={select}
            className="min-w-0 flex-1 gap-0"
          >
            <ExtensionTabs tabs={tabs} />
            <TabsContent
              value="docs"
              forceMount
              className="min-w-0 space-y-4 data-[state=inactive]:hidden"
            >
              {tombstonePanel}
              {active === 'docs' &&
                !pluginReady &&
                !tombstone &&
                !awaitingPermission && (
                  <PluginNotReady
                    awaitingPermission={false}
                    disabled={!pluginInfo.enabled}
                    onReview={() => select('permissions')}
                  />
                )}
              {!!pluginInfo.components.length && (
                <div className="flex flex-wrap items-center gap-2">
                  {componentBadges}
                </div>
              )}
              <PluginPermissions
                installationView
                reviewRequested={tab === 'permissions'}
                author={pluginAuthor}
                name={pluginName}
                onChange={() => void reloadUntilMounted()}
              />
              {tombstone ? (
                <p className="text-sm text-muted-foreground">
                  {t('pluginTombstone.docsUnavailable')}
                </p>
              ) : (
                pluginReady &&
                active === 'docs' && (
                  <PluginReadme
                    key={`readme-${panelsKey}`}
                    pluginAuthor={pluginAuthor}
                    pluginName={pluginName}
                  />
                )
              )}
            </TabsContent>
            {/* Keep a visited editor alive while checking docs or logs. */}
            <TabsContent
              value="config"
              forceMount
              className="mx-auto w-full max-w-3xl space-y-6 data-[state=inactive]:hidden"
            >
              {active === 'config' && tombstonePanel}
              {!pluginReady
                ? active === 'config' &&
                  !tombstone && (
                    <PluginNotReady
                      awaitingPermission={awaitingPermission}
                      disabled={!pluginInfo.enabled}
                      onReview={() => select('permissions')}
                    />
                  )
                : (openedSettings || active === 'config') && (
                    <fieldset className="min-w-0" disabled={!canManage}>
                      <PluginForm
                        key={`form-${panelsKey}`}
                        pluginAuthor={pluginAuthor}
                        pluginName={pluginName}
                        onDirtyChange={setConfigDirty}
                        onFormSubmit={handleFormSubmit}
                      />
                    </fieldset>
                  )}
              {canManage && (
                <ExtensionDelete
                  title={t('plugins.deletePlugin')}
                  hint={t('plugins.dangerZoneDescription')}
                  open={showDeleteConfirm}
                  onOpenChange={(open) => {
                    if (open) setDeleteData(false);
                    setShowDeleteConfirm(open);
                  }}
                >
                  {deleteContent}
                </ExtensionDelete>
              )}
            </TabsContent>
            {hasWebhooks && !tombstone && (
              <TabsContent value="webhooks" className="min-w-0">
                <PluginWebhooks
                  key={`webhooks-${panelsKey}`}
                  pluginAuthor={pluginAuthor}
                  pluginName={pluginName}
                />
              </TabsContent>
            )}
            {logsSupported && (
              <TabsContent
                value="logs"
                className="h-[max(24rem,calc(100dvh-22rem))] min-w-0 flex-none overflow-hidden"
              >
                <PluginLogs
                  key={`logs-${panelsKey}`}
                  pluginAuthor={pluginAuthor}
                  pluginName={pluginName}
                />
              </TabsContent>
            )}
          </Tabs>
        </div>
      </div>

      <Dialog open={showUpdateConfirm} onOpenChange={setShowUpdateConfirm}>
        <DialogContent
          onCloseAutoFocus={(event) => {
            if (updateButton.current && !updateSubmitting) {
              event.preventDefault();
              updateButton.current.focus();
            }
          }}
        >
          <DialogHeader className="text-left">
            <DialogTitle>{t('plugins.updateConfirm')}</DialogTitle>
            <DialogDescription className="wrap-anywhere">
              {t('plugins.confirmUpdatePluginVersion', {
                author: pluginAuthor,
                name: pluginName,
                from: installedVersion,
                to: latestVersion,
              })}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter className="flex-row flex-wrap justify-end">
            <Button
              variant="outline"
              onClick={() => setShowUpdateConfirm(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button onClick={executeUpdate} disabled={updateSubmitting}>
              {updateSubmitting
                ? t('plugins.updating')
                : t('plugins.confirmUpdate')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {showSpaceUpload && (
        <PluginSpaceUploadDialog
          author={pluginAuthor}
          name={pluginName}
          open
          onOpenChange={(open) => {
            if (!open) setShowSpaceUpload(false);
          }}
          onUploaded={() => {
            void refreshPlugins();
            setLoadAttempt((attempt) => attempt + 1);
          }}
        />
      )}
    </>
  );
}
