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
import { Badge } from '@/components/ui/badge';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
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
  Trash2,
  Upload,
} from 'lucide-react';
import { getCloudServiceClient } from '@/app/infra/http';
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
}: {
  awaitingPermission: boolean;
}) {
  const { t } = useTranslation();
  return awaitingPermission ? (
    <div
      role="status"
      data-testid="plugin-awaiting-permission"
      className="flex items-start gap-3 rounded-lg border border-amber-300/60 bg-amber-50 p-4 text-sm dark:border-amber-500/40 dark:bg-amber-950/30"
    >
      <ShieldAlert className="mt-0.5 size-5 shrink-0 text-amber-600 dark:text-amber-400" />
      <div className="space-y-1">
        <p className="font-medium">{t('plugins.notReady.awaitingTitle')}</p>
        <p className="text-muted-foreground">
          {t('plugins.notReady.awaitingDescription')}
        </p>
      </div>
    </div>
  ) : (
    <div
      role="status"
      className="flex items-center gap-2 rounded-lg border p-4 text-sm text-muted-foreground"
    >
      <Loader2 className="size-4 animate-spin" />
      {t('plugins.notReady.starting')}
    </div>
  );
}

export default function PluginDetailContent({ id }: { id: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { plugins, setDetailEntityName, refreshPlugins } = useSidebarData();
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [pluginInfo, setPluginInfo] = useState<Plugin | null>(null);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [deleteData, setDeleteData] = useState(false);
  const [showSpaceUpload, setShowSpaceUpload] = useState(false);
  const [latestVersion, setLatestVersion] = useState<string | null>(null);
  const [showUpdateConfirm, setShowUpdateConfirm] = useState(false);
  const [updateSubmitting, setUpdateSubmitting] = useState(false);
  // Bumped once a freshly confirmed plugin is running, so panels that load
  // their own data (settings form, readme, logs) fetch again.
  const [panelsKey, setPanelsKey] = useState(0);
  const {
    addTask,
    setSelectedTaskId,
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
  }, [pluginAuthor, pluginName, panelsKey]);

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
      _taskId: number,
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
        toast.success(t('plugins.updateSuccess'));
        void refreshPlugins();
        setLoadAttempt((attempt) => attempt + 1);
      } else {
        toast.error(t('plugins.updateError') + (error ?? ''));
      }
    };
    registerOnTaskComplete(onComplete);
    return () => unregisterOnTaskComplete(onComplete);
  }, [registerOnTaskComplete, unregisterOnTaskComplete, refreshPlugins, t]);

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

  const sourceBadge = plugin?.debug ? (
    <Badge
      variant="outline"
      className="shrink-0 border-amber-500/30 bg-amber-500/10 text-xs text-amber-800 dark:text-amber-300"
    >
      <Bug className="size-3.5" />
      {t('plugins.debugging')}
    </Badge>
  ) : plugin?.installSource === 'github' ? (
    <Badge
      variant="outline"
      className="shrink-0 border-transparent bg-(--lb-selection) text-xs text-(--lb-link)"
    >
      {t('plugins.fromGithub')}
    </Badge>
  ) : plugin?.installSource === 'local' ? (
    <Badge
      variant="outline"
      className="shrink-0 border-emerald-500/25 bg-emerald-500/10 text-xs text-emerald-700 dark:text-emerald-300"
    >
      {t('plugins.fromLocal')}
    </Badge>
  ) : plugin?.installSource === 'marketplace' ? (
    <Badge
      variant="outline"
      className="shrink-0 border-purple-400 text-[0.7rem] text-purple-400"
    >
      {t('plugins.fromMarketplace')}
    </Badge>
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

  const dangerZone = (
    <Card className="border-destructive/50">
      <CardHeader>
        <CardTitle className="text-destructive">
          {t('plugins.dangerZone')}
        </CardTitle>
        <CardDescription>{t('plugins.dangerZoneDescription')}</CardDescription>
      </CardHeader>
      <CardContent>
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1">
            <p className="text-sm font-medium">{t('plugins.deletePlugin')}</p>
            <p className="text-sm text-muted-foreground">
              {t('plugins.confirmDeletePlugin', {
                author: pluginAuthor,
                name: pluginName,
              })}
            </p>
          </div>
          <Button
            type="button"
            variant="destructive"
            size="sm"
            onClick={() => setShowDeleteConfirm(true)}
            className="shrink-0"
          >
            <Trash2 className="mr-1.5 size-4" />
            {t('common.delete')}
          </Button>
        </div>
      </CardContent>
    </Card>
  );

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!pluginInfo) return <EntityLoadState />;
  const awaitingPermission = Boolean(
    pluginInfo.permission_status?.pending_confirmation,
  );
  // Only a plugin that is not loaded at all is "starting"; once mounted its
  // own panels report their state (runtime: unmounted → mounted → initialized).
  const tombstone =
    pluginInfo.status === 'tombstoned' ? (pluginInfo.tombstone ?? null) : null;
  const pluginReady =
    !tombstone && !awaitingPermission && pluginInfo.status !== 'unmounted';
  const logsSupported =
    !tombstone && (logsSupportedByRuntime ?? !pluginInfo.debug);
  const tombstonePanel = tombstone && (
    <PluginTombstonedPanel
      author={pluginAuthor}
      name={pluginName}
      tombstone={tombstone}
    />
  );

  const docsPanel = tombstone ? (
    <p className="text-sm text-muted-foreground">
      {t('pluginTombstone.docsUnavailable')}
    </p>
  ) : pluginReady ? (
    <PluginReadme
      key={`readme-${panelsKey}`}
      pluginAuthor={pluginAuthor}
      pluginName={pluginName}
    />
  ) : (
    <PluginNotReady awaitingPermission={awaitingPermission} />
  );

  const hasWebhooks = pluginInfo.components.some(
    (component) => component.manifest.manifest.kind === 'Webhook',
  );

  return (
    <>
      <div className="flex h-full flex-col">
        <div className="flex shrink-0 flex-col gap-2 pb-4">
          <div className="flex min-w-0 flex-wrap items-center gap-3">
            <h1 className="truncate text-xl font-semibold">{title}</h1>
            {canUploadToSpace && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="order-last ml-auto shrink-0"
                onClick={() => setShowSpaceUpload(true)}
              >
                <Upload className="mr-1.5 size-4" />
                {t('plugins.spaceUpload.menuAction')}
              </Button>
            )}
            {hasUpdate && !tombstone && (
              <Button
                type="button"
                size="sm"
                className="order-last ml-auto shrink-0"
                onClick={() => setShowUpdateConfirm(true)}
              >
                <ArrowUp className="mr-1.5 size-4" />
                {t('plugins.updateToVersion', { version: latestVersion })}
              </Button>
            )}
            <Badge variant="outline" className="shrink-0 text-[0.7rem]">
              <Puzzle className="size-3.5" />
              {t('market.typePlugin')}
            </Badge>
            {installedVersion && (
              <Badge
                variant="outline"
                className="shrink-0 font-mono text-[0.7rem]"
                title={t('plugins.installedVersion', {
                  version: installedVersion,
                })}
              >
                v{installedVersion}
              </Badge>
            )}
            {sourceBadge}
            {componentBadges}
          </div>
          {description && (
            <p className="line-clamp-2 text-sm text-muted-foreground">
              {description}
            </p>
          )}
          <PluginCompatibilityWarning
            compatibility={pluginInfo.compatibility}
            context="installed"
            className="mt-1"
          />
        </div>

        <div className="flex min-h-0 max-w-full flex-1 flex-col gap-6 overflow-y-auto overscroll-none md:flex-row md:overflow-hidden">
          <div className="min-w-0 max-w-full space-y-4 pb-6 md:min-h-0 md:w-[380px] md:flex-shrink-0 md:overflow-y-auto md:overflow-x-hidden md:overscroll-none xl:w-[420px]">
            {tombstonePanel ||
              (pluginReady ? (
                <PluginForm
                  key={`form-${panelsKey}`}
                  pluginAuthor={pluginAuthor}
                  pluginName={pluginName}
                  onFormSubmit={handleFormSubmit}
                />
              ) : (
                <PluginNotReady awaitingPermission={awaitingPermission} />
              ))}
            {hasWebhooks && !tombstone && (
              <PluginWebhooks
                key={`webhooks-${panelsKey}`}
                pluginAuthor={pluginAuthor}
                pluginName={pluginName}
              />
            )}
            <PluginPermissions
              author={pluginAuthor}
              name={pluginName}
              onChange={() => void reloadUntilMounted()}
            />
            {dangerZone}
          </div>
          <div className="hidden w-px shrink-0 bg-border md:block" />
          <div className="flex min-w-0 flex-1 flex-col pb-6 md:min-h-0 md:overflow-hidden">
            {logsSupported ? (
              <Tabs
                defaultValue="docs"
                className="flex min-h-0 flex-1 flex-col"
              >
                <TabsList className="mb-2 shrink-0">
                  <TabsTrigger value="docs" className="flex-none px-4">
                    {t('plugins.tabDocs')}
                  </TabsTrigger>
                  <TabsTrigger value="logs" className="flex-none px-4">
                    {t('plugins.tabLogs')}
                  </TabsTrigger>
                </TabsList>
                <TabsContent
                  value="docs"
                  className="min-h-0 flex-1 md:overflow-y-auto md:overflow-x-hidden md:overscroll-none"
                >
                  {docsPanel}
                </TabsContent>
                <TabsContent
                  value="logs"
                  className="min-h-0 flex-1 md:overflow-hidden"
                >
                  <PluginLogs
                    key={`logs-${panelsKey}`}
                    pluginAuthor={pluginAuthor}
                    pluginName={pluginName}
                  />
                </TabsContent>
              </Tabs>
            ) : (
              <div className="min-h-0 flex-1 md:overflow-y-auto md:overflow-x-hidden md:overscroll-none">
                {docsPanel}
              </div>
            )}
          </div>
        </div>
      </div>

      <Dialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('plugins.deleteConfirm')}</DialogTitle>
            <DialogDescription>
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
          <DialogFooter>
            {asyncTask.status === AsyncTaskStatus.WAIT_INPUT && (
              <Button
                variant="outline"
                onClick={() => setShowDeleteConfirm(false)}
              >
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
      </Dialog>
      <Dialog open={showUpdateConfirm} onOpenChange={setShowUpdateConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('plugins.updateConfirm')}</DialogTitle>
            <DialogDescription>
              {t('plugins.confirmUpdatePluginVersion', {
                author: pluginAuthor,
                name: pluginName,
                from: installedVersion,
                to: latestVersion,
              })}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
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
