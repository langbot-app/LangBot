import {
  useState,
  useRef,
  useEffect,
  useCallback,
  forwardRef,
  useImperativeHandle,
} from 'react';
import { useNavigate } from 'react-router-dom';
import { ExtensionCardVO, ExtensionType } from './ExtensionCardVO';
import ExtensionCardComponent from './ExtensionCardComponent';
import PluginSpaceUploadDialog from './PluginSpaceUploadDialog';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Switch } from '@/components/ui/switch';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
import styles from '@/app/home/plugins/plugins.module.css';
import { httpClient } from '@/app/infra/http/HttpClient';
import LoadErrorState from '@/components/LoadErrorState';
import {
  getCloudServiceClientSync,
  useCurrentWorkspace,
} from '@/app/infra/http';
import { isNewerVersion } from '@/app/utils/versionCompare';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { useTranslation } from 'react-i18next';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { toast } from 'sonner';
import { useAsyncTask, AsyncTaskStatus } from '@/hooks/useAsyncTask';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import {
  ArrowRight,
  Loader2,
  Layers3,
  Puzzle,
  Search,
  Server,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
} from 'lucide-react';
import {
  pluginTaskKey,
  usePluginInstallTasks,
} from '@/app/home/plugins/components/plugin-install-task';
import { installableVersion } from '@/app/infra/entities/plugin';
import {
  PluginTombstoneSummary,
  PluginIdlePolicyNotice,
  usePluginTombstone,
} from '@/app/home/plugins/components/plugin-tombstone';

export interface PluginInstalledComponentRef {
  refreshPluginList: () => void;
}

enum ExtensionOperationType {
  DELETE = 'DELETE',
  UPDATE = 'UPDATE',
}

type FilterType = 'all' | ExtensionType;

const FilterOptions = [
  {
    value: 'all' as FilterType,
    labelKey: 'plugins.allFormatsShort',
    icon: null,
  },
  {
    value: 'plugin' as FilterType,
    labelKey: 'market.typePlugin',
    icon: Puzzle,
  },
  {
    value: 'mcp' as FilterType,
    labelKey: 'market.typeMCP',
    icon: Server,
  },
  {
    value: 'skill' as FilterType,
    labelKey: 'market.typeSkill',
    icon: Sparkles,
  },
];

function sortExtensionsWithDebugFirst(
  items: ExtensionCardVO[],
): ExtensionCardVO[] {
  return [...items].sort((a, b) => {
    const aDebug = Boolean(a.debug);
    const bDebug = Boolean(b.debug);
    if (aDebug !== bDebug) return aDebug ? -1 : 1;
    return (a.label || a.name).localeCompare(b.label || b.name, undefined, {
      sensitivity: 'base',
    });
  });
}

interface PluginInstalledComponentProps {
  /** Free-text filter over label / name / author / description. */
  searchQuery?: string;
  /** Invoked when the user clears the search from the empty state. */
  onClearSearch?: () => void;
}

const PluginInstalledComponent = forwardRef<
  PluginInstalledComponentRef,
  PluginInstalledComponentProps
>(({ searchQuery = '', onClearSearch }, ref) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { addTask, selectedTask, setSelectedTaskId } = usePluginInstallTasks();
  const [filterType, setFilterType] = useState<FilterType>('all');
  const {
    refreshPlugins,
    refreshMCPServers,
    refreshSkills,
    extensionsGroupByType: groupByType,
    setExtensionsGroupByType: setGroupByType,
  } = useSidebarData();
  const { refresh: refreshTombstones, restore: restorePlugin } =
    usePluginTombstone();
  const [extensionList, setExtensionList] = useState<ExtensionCardVO[]>([]);
  const canManage =
    !!useCurrentWorkspace()?.permissions.includes('resource.manage');
  const [loadError, setLoadError] = useState(false);
  const [loading, setLoading] = useState<boolean>(true);
  const operationTrigger = useRef<HTMLButtonElement>(null);
  const [showOperationModal, setShowOperationModal] = useState(false);
  const [operationType, setOperationType] = useState<ExtensionOperationType>(
    ExtensionOperationType.DELETE,
  );
  const [targetExtension, setTargetExtension] =
    useState<ExtensionCardVO | null>(null);
  const [deleteData, setDeleteData] = useState<boolean>(false);
  const [spaceUploadTarget, setSpaceUploadTarget] =
    useState<ExtensionCardVO | null>(null);

  const asyncTask = useAsyncTask({
    onSuccess: () => {
      toast.success(t('plugins.deleteSuccess'));
      setShowOperationModal(false);
      getExtensionList();
      refreshPlugins();
      refreshMCPServers();
      refreshSkills();
    },
    onError: () => {},
  });

  const getExtensionList = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      try {
        const client = getCloudServiceClientSync();

        const [extensionsResp, marketplacePlugins] = await Promise.all([
          httpClient.getExtensions(),
          client.getAllMarketplacePlugins().catch(() => []),
        ]);

        const marketplacePluginMap = new Map<string, any>();
        marketplacePlugins.forEach((plugin: any) => {
          const key = `${plugin.author}/${plugin.name}`;
          marketplacePluginMap.set(key, plugin);
        });

        const extensions: ExtensionCardVO[] = [];

        for (const item of extensionsResp.extensions) {
          if (item.type === 'plugin') {
            const plugin = item.plugin;
            const meta = plugin.manifest.manifest.metadata;
            const author = meta.author ?? '';
            const name = meta.name;
            const marketplaceKey = `${author}/${name}`;
            const marketplacePlugin = marketplacePluginMap.get(marketplaceKey);

            let hasUpdate = false;
            if (plugin.install_source === 'marketplace' && marketplacePlugin) {
              // Only offer an update this Core can actually install.
              const candidate = installableVersion(marketplacePlugin);
              if (candidate) {
                hasUpdate = isNewerVersion(candidate, meta.version ?? '');
              }
            }

            extensions.push(
              new ExtensionCardVO({
                id: marketplaceKey,
                author,
                label: extractI18nObject(meta.label) || name,
                name,
                description: extractI18nObject(
                  meta.description ?? { en_US: '', zh_Hans: '' },
                ),
                version: meta.version ?? '',
                enabled: plugin.enabled,
                permission_status: plugin.permission_status,
                compatibility: plugin.compatibility,
                type: marketplacePlugin?.type || 'plugin',
                // Icon is resolved by ExtensionCardComponent through the shared
                // installed-plugin hook (authenticated fetch in multi-Workspace
                // deployments); the public /icon route 404s there.
                install_source: plugin.install_source,
                install_info: plugin.install_info,
                status: plugin.status,
                debug: plugin.debug,
                hasUpdate,
                tombstone: plugin.tombstone ?? null,
              }),
            );
          } else if (item.type === 'mcp') {
            const server = item.server;
            extensions.push(
              new ExtensionCardVO({
                id: server.name,
                author: '',
                label: server.name.replace(/__/g, '/'),
                name: server.name,
                description: '',
                version: '',
                enabled: server.enable,
                type: 'mcp',
                iconURL: httpClient.getPluginIconURL('mcp', server.name),
                status: server.runtime_info?.status,
                runtimeStatus: server.runtime_info?.status,
                tools: server.runtime_info?.tool_count || 0,
                mode: server.mode,
              }),
            );
          } else if (item.type === 'skill') {
            const skill = item.skill;
            extensions.push(
              new ExtensionCardVO({
                id: skill.name,
                author: '',
                label: skill.display_name || skill.name,
                name: skill.name,
                description: skill.description || '',
                version: '',
                enabled: true,
                type: 'skill',
                iconURL: httpClient.getPluginIconURL('skill', skill.name),
              }),
            );
          }
        }

        setLoadError(false);
        setExtensionList(sortExtensionsWithDebugFirst(extensions));
        // Keep the unloaded-plugin summary in step with the list (e.g. after
        // an unloaded plugin was deleted).
        if (!silent) void refreshTombstones();
      } catch (error) {
        console.error('Failed to fetch extension list:', error);
        if (!silent) {
          setExtensionList([]);
          setLoadError(true);
        }
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [refreshTombstones],
  );

  useEffect(() => {
    void getExtensionList();
  }, [getExtensionList]);

  // While any MCP server is still connecting, poll quietly so the status badge
  // transitions (connecting -> connected/error) without a manual refresh.
  useEffect(() => {
    const hasConnecting = extensionList.some(
      (e) => e.type === 'mcp' && e.enabled && e.runtimeStatus === 'connecting',
    );
    if (!hasConnecting) return;
    const timer = setInterval(() => {
      getExtensionList(true);
    }, 3000);
    return () => clearInterval(timer);
  }, [extensionList, getExtensionList]);

  useImperativeHandle(ref, () => ({
    refreshPluginList: getExtensionList,
  }));

  function handleExtensionClick(extension: ExtensionCardVO) {
    if (extension.type === 'mcp') {
      navigate(`/home/mcp?id=${encodeURIComponent(extension.id)}`);
    } else if (extension.type === 'skill') {
      navigate(`/home/skills?id=${encodeURIComponent(extension.id)}`);
    } else {
      const extensionId = `${extension.author}/${extension.name}`;
      navigate(`/home/extensions?id=${encodeURIComponent(extensionId)}`);
    }
  }

  function handleExtensionDelete(
    extension: ExtensionCardVO,
    trigger: HTMLButtonElement | null,
  ) {
    operationTrigger.current = trigger;
    setTargetExtension(extension);
    setOperationType(ExtensionOperationType.DELETE);
    setShowOperationModal(true);
    setDeleteData(false);
    asyncTask.reset();
  }

  function handleExtensionUpdate(
    extension: ExtensionCardVO,
    trigger: HTMLButtonElement | null,
  ) {
    operationTrigger.current = trigger;
    setTargetExtension(extension);
    setOperationType(ExtensionOperationType.UPDATE);
    setShowOperationModal(true);
    asyncTask.reset();
  }

  function executeOperation() {
    if (!targetExtension) return;

    if (targetExtension.type === 'mcp') {
      httpClient
        .deleteMCPServer(targetExtension.name)
        .then(() => {
          toast.success(t('mcp.deleteSuccess'));
          setShowOperationModal(false);
          getExtensionList();
          refreshMCPServers();
        })
        .catch((error) => {
          toast.error(t('mcp.deleteError') + error.message);
        });
      return;
    }

    if (targetExtension.type === 'skill') {
      httpClient
        .deleteSkill(targetExtension.name)
        .then(() => {
          toast.success(t('skills.deleteSuccess'));
          setShowOperationModal(false);
          getExtensionList();
          refreshSkills();
        })
        .catch((error) => {
          toast.error(t('skills.deleteError') + error.message);
        });
      return;
    }

    if (operationType === ExtensionOperationType.UPDATE) {
      httpClient
        .upgradePlugin(targetExtension.author, targetExtension.name)
        .then((res) => {
          addTask({
            taskId: res.task_id,
            pluginName: `${targetExtension.author}/${targetExtension.name}`,
            source: 'marketplace',
            extensionType: 'plugin',
            operation: 'upgrade',
          });
          setSelectedTaskId(
            pluginTaskKey(res.task_id, 'marketplace', 'upgrade'),
          );
          setShowOperationModal(false);
          setTargetExtension(null);
          asyncTask.reset();
        })
        .catch((error) => {
          toast.error(t('plugins.updateError') + error.message);
        });
      return;
    }

    httpClient
      .removePlugin(targetExtension.author, targetExtension.name, deleteData)
      .then((res) => {
        asyncTask.startTask(res.task_id);
      })
      .catch((error) => {
        toast.error(t('plugins.deleteError') + error.message);
      });
  }

  // Match the query against the fields a user can actually see on the card
  // (label / name / author) plus the description, case-insensitively.
  const normalizedQuery = searchQuery.trim().toLowerCase();
  const matches = extensionList.filter(
    (ext) =>
      !normalizedQuery ||
      [ext.label, ext.name, ext.author, ext.description].some((field) =>
        field?.toLowerCase().includes(normalizedQuery),
      ),
  );
  const byType = {
    all: matches,
    plugin: matches.filter((item) => item.type === 'plugin'),
    mcp: matches.filter((item) => item.type === 'mcp'),
    skill: matches.filter((item) => item.type === 'skill'),
  };
  const filteredExtensions = byType[filterType];
  const showGrouped = groupByType && filterType === 'all';
  const groups = showGrouped
    ? FilterOptions.filter(
        ({ value }) => value !== 'all' && byType[value].length,
      )
    : FilterOptions.filter(({ value }) => value === filterType);

  const getOperationConfirmMessage = () => {
    if (!targetExtension) return '';
    if (targetExtension.type === 'mcp') {
      return t('mcp.confirmDeleteServer');
    }
    if (targetExtension.type === 'skill') {
      return t('skills.deleteConfirmation');
    }
    return t(
      operationType === ExtensionOperationType.UPDATE
        ? 'plugins.confirmUpdatePlugin'
        : 'plugins.confirmDeletePlugin',
      {
        author: targetExtension.author,
        name: targetExtension.name,
      },
    );
  };

  const pendingPermissionExtensions = extensionList.filter(
    (extension) => extension.permission_status?.pending_confirmation,
  );

  return (
    <>
      <div className="mx-1 mb-4 flex shrink-0 items-center justify-between gap-2 @lg:mx-5">
        <Tabs
          value={filterType}
          onValueChange={(value) => setFilterType(value as FilterType)}
          className="min-w-0"
        >
          <TabsList
            className={
              styles.catalogChoices +
              ' max-w-full justify-start overflow-x-auto bg-transparent p-0'
            }
            aria-label={t('market.filters.technicalType')}
          >
            {FilterOptions.map(({ value, labelKey, icon: Icon }) => (
              <TabsTrigger
                key={value}
                value={value}
                className="flex-none gap-1 px-1.5 text-xs @[22rem]:gap-1.5 @[22rem]:px-2 @[22rem]:text-sm @[36rem]:px-3"
              >
                {Icon && <Icon className="hidden size-4 @[34rem]:block" />}
                {t(labelKey)}
                {!loading && (
                  <span
                    aria-hidden
                    className="hidden text-xs font-normal tabular-nums text-muted-foreground @[26rem]:inline"
                  >
                    {byType[value].length}
                  </span>
                )}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        <div className="hidden shrink-0 items-center gap-2 @[46rem]:flex">
          <Label
            htmlFor="group-by-type"
            className="cursor-pointer font-normal text-muted-foreground"
          >
            {t('plugins.groupByType')}
          </Label>
          <Switch
            id="group-by-type"
            checked={showGrouped}
            onCheckedChange={setGroupByType}
            disabled={filterType !== 'all'}
          />
        </div>
        <Button
          variant={showGrouped ? 'secondary' : 'ghost'}
          size="icon"
          className="size-8 aria-pressed:bg-(--lb-selection) aria-pressed:text-(--lb-link) @[46rem]:hidden"
          aria-label={t('plugins.groupByType')}
          title={t('plugins.groupByType')}
          aria-pressed={showGrouped}
          disabled={filterType !== 'all'}
          onClick={() => setGroupByType(!groupByType)}
        >
          <Layers3 />
        </Button>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-1 pb-4 @lg:px-5">
        <div className="mb-4 flex flex-col gap-3 empty:hidden">
          <PluginTombstoneSummary />
          <PluginIdlePolicyNotice />
        </div>
        {pendingPermissionExtensions.length > 0 && (
          <section
            aria-label={t('pluginPermissions.pending')}
            className="mb-4 rounded-(--lb-radius-card) border border-amber-500/50 bg-amber-500/5"
          >
            <div className="flex items-center gap-2 px-4 pt-3 pb-2">
              <ShieldAlert className="size-4 text-amber-600" />
              <h2 className="text-sm font-semibold">
                {t('pluginPermissions.pending')}
              </h2>
              <span className="text-xs text-muted-foreground">
                {t('pluginPermissions.pendingCount', {
                  count: pendingPermissionExtensions.length,
                })}
              </span>
            </div>
            <ul className="space-y-1 pb-2">
              {pendingPermissionExtensions.map((extension) => (
                <li
                  key={extension.id}
                  className="flex items-center justify-between gap-3 px-4 py-2"
                >
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="truncate text-sm font-medium">
                      {extension.label}
                    </span>
                    <span className="truncate font-mono text-xs text-muted-foreground">
                      {extension.author}/{extension.name}
                    </span>
                    {extension.permission_status?.compatibility_mode && (
                      <Badge
                        variant="outline"
                        className="h-5 shrink-0 border-amber-500/60 px-1.5 text-[11px] text-amber-700 dark:text-amber-400"
                      >
                        {t('pluginPermissions.undeclared')}
                      </Badge>
                    )}
                  </div>
                  <Button
                    size="sm"
                    className="group shrink-0"
                    onClick={() => handleExtensionClick(extension)}
                    aria-label={t('pluginPermissions.reviewLabel')}
                  >
                    <ShieldCheck aria-hidden="true" />
                    {t('pluginPermissions.review')}
                    <ArrowRight
                      className="transition-transform group-hover:translate-x-0.5 motion-reduce:transition-none"
                      aria-hidden="true"
                    />
                  </Button>
                </li>
              ))}
            </ul>
          </section>
        )}
        <Dialog
          open={showOperationModal}
          onOpenChange={(open) => {
            if (!open) {
              setShowOperationModal(false);
              setTargetExtension(null);
              asyncTask.reset();
            }
          }}
        >
          <DialogContent
            className="max-h-[85dvh] overflow-y-auto sm:max-w-md"
            onCloseAutoFocus={(event) => {
              if (operationTrigger.current?.isConnected && !selectedTask) {
                event.preventDefault();
                operationTrigger.current.focus();
              }
            }}
          >
            <DialogHeader className="text-left">
              <DialogTitle className="pr-6 leading-snug wrap-anywhere">
                {operationType === ExtensionOperationType.DELETE
                  ? t('plugins.deleteConfirm')
                  : t('plugins.updateConfirm')}
              </DialogTitle>
            </DialogHeader>
            <DialogDescription asChild>
              <div className="min-w-0 wrap-anywhere">
                {asyncTask.status === AsyncTaskStatus.WAIT_INPUT && (
                  <div className="flex flex-col gap-4">
                    <div>
                      {targetExtension && targetExtension.type !== 'plugin' && (
                        <span className="mb-1 block font-medium text-foreground">
                          {targetExtension.label || targetExtension.name}
                        </span>
                      )}
                      {getOperationConfirmMessage()}
                    </div>
                    {operationType === ExtensionOperationType.DELETE &&
                      targetExtension?.type === 'plugin' && (
                        <div className="flex items-center space-x-2">
                          <Checkbox
                            id="delete-data"
                            checked={deleteData}
                            onCheckedChange={(checked) =>
                              setDeleteData(checked === true)
                            }
                          />
                          <label
                            htmlFor="delete-data"
                            className="text-sm font-medium leading-none peer-disabled:cursor-not-allowed peer-disabled:opacity-70 cursor-pointer"
                          >
                            {t('plugins.deleteDataCheckbox')}
                          </label>
                        </div>
                      )}
                  </div>
                )}
                {asyncTask.status === AsyncTaskStatus.RUNNING && (
                  <div>
                    {operationType === ExtensionOperationType.DELETE
                      ? t('plugins.deleting')
                      : t('plugins.updating')}
                  </div>
                )}
                {asyncTask.status === AsyncTaskStatus.ERROR && (
                  <div>
                    {operationType === ExtensionOperationType.DELETE
                      ? t('plugins.deleteError')
                      : t('plugins.updateError')}
                    <div className="text-red-500">{asyncTask.error}</div>
                  </div>
                )}
              </div>
            </DialogDescription>
            <DialogFooter className="flex-row flex-wrap justify-end">
              {asyncTask.status === AsyncTaskStatus.WAIT_INPUT && (
                <Button
                  variant="outline"
                  onClick={() => {
                    setShowOperationModal(false);
                    setTargetExtension(null);
                    asyncTask.reset();
                  }}
                >
                  {t('plugins.cancel')}
                </Button>
              )}
              {asyncTask.status === AsyncTaskStatus.WAIT_INPUT && (
                <Button
                  variant={
                    operationType === ExtensionOperationType.DELETE
                      ? 'destructive'
                      : 'default'
                  }
                  onClick={() => {
                    executeOperation();
                  }}
                >
                  {operationType === ExtensionOperationType.DELETE
                    ? t('plugins.confirmDelete')
                    : t('plugins.confirmUpdate')}
                </Button>
              )}
              {asyncTask.status === AsyncTaskStatus.RUNNING && (
                <Button
                  variant={
                    operationType === ExtensionOperationType.DELETE
                      ? 'destructive'
                      : 'default'
                  }
                  disabled
                >
                  {operationType === ExtensionOperationType.DELETE
                    ? t('plugins.deleting')
                    : t('plugins.updating')}
                </Button>
              )}
              {asyncTask.status === AsyncTaskStatus.ERROR && (
                <Button
                  variant="default"
                  onClick={() => {
                    setShowOperationModal(false);
                    asyncTask.reset();
                  }}
                >
                  {t('plugins.close')}
                </Button>
              )}
            </DialogFooter>
          </DialogContent>
        </Dialog>

        {loading ? (
          <div
            role="status"
            className="flex min-h-[40vh] items-center justify-center gap-2 text-sm text-muted-foreground"
          >
            <Loader2 className="size-4 animate-spin" />
            {t('plugins.loadingExtensions')}
          </div>
        ) : loadError ? (
          <LoadErrorState onRetry={() => void getExtensionList()} />
        ) : filteredExtensions.length === 0 ? (
          <div className="flex min-h-[48vh] flex-col items-center justify-center gap-3 text-center">
            <div className="rounded-xl bg-muted p-3 text-muted-foreground">
              {normalizedQuery ? (
                <Search className="size-6" />
              ) : (
                <Puzzle className="size-6" />
              )}
            </div>
            <p className="max-w-sm text-sm font-medium [overflow-wrap:anywhere]">
              {normalizedQuery
                ? t('plugins.noMatchingExtensions', {
                    query: searchQuery.trim(),
                  })
                : t('plugins.noExtensionInstalled')}
            </p>
            {!normalizedQuery && canManage && (
              <Button
                variant="outline"
                onClick={() =>
                  navigate(
                    '/home/add-extension' +
                      (filterType === 'all' ? '' : '?type=' + filterType),
                  )
                }
              >
                {t('plugins.marketplace')}
                <ArrowRight />
              </Button>
            )}
            {normalizedQuery && (
              <Button variant="outline" size="sm" onClick={onClearSearch}>
                {t('common.clear')}
              </Button>
            )}
          </div>
        ) : (
          <div className="flex flex-col gap-6">
            {groups.map(({ value, labelKey, icon: Icon }) => (
              <div key={showGrouped ? value : 'flat'}>
                {showGrouped && (
                  <h2 className="mb-3 flex items-center gap-2 text-xl font-semibold tracking-tight">
                    {Icon && <Icon className="size-4 text-muted-foreground" />}
                    {t(labelKey)}
                    <span className="text-xs text-muted-foreground">
                      {byType[value].length}
                    </span>
                  </h2>
                )}
                <div className={styles.pluginListContainer}>
                  {byType[value].map((vo) => (
                    <ExtensionCardComponent
                      key={vo.type + ':' + vo.id}
                      cardVO={vo}
                      canManage={canManage}
                      onCardClick={() => handleExtensionClick(vo)}
                      onDeleteClick={handleExtensionDelete}
                      onUpgradeClick={
                        vo.type === 'plugin' ? handleExtensionUpdate : undefined
                      }
                      onUploadToSpace={() => setSpaceUploadTarget(vo)}
                      onRestoreClick={() =>
                        void restorePlugin(vo.author, vo.name)
                      }
                    />
                  ))}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {spaceUploadTarget && (
        <PluginSpaceUploadDialog
          author={spaceUploadTarget.author}
          name={spaceUploadTarget.name}
          open
          onOpenChange={(open) => {
            if (!open) setSpaceUploadTarget(null);
          }}
          onUploaded={() => {
            getExtensionList(true);
            refreshPlugins();
          }}
        />
      )}
    </>
  );
});

export default PluginInstalledComponent;
