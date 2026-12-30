import { Link } from 'react-router-dom';
import { knowledgeErrorMessage } from '../../knowledge-error';
import { spaceLink } from '@/lib/space-link';
import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Check, ChevronRight, ExternalLink, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { cn } from '@/lib/utils';
import type { KnowledgeEngine } from '@/app/infra/entities/api';
import type { PluginV4 } from '@/app/infra/entities/plugin';
import { getCloudServiceClientSync } from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import {
  InstallStage,
  usePluginInstallTasks,
} from '@/app/home/plugins/components/plugin-install-task';
import MarketplaceInstallButton from '@/app/home/components/MarketplaceInstallButton';
import {
  KnowledgeEngineMarketplaceError,
  installMarketplaceKnowledgeEngine,
  knowledgeEnginePluginId,
  loadKnowledgeEngineCatalog,
  readPendingKnowledgeEngineInstall,
  resumePendingKnowledgeEngineInstall,
  subscribePendingKnowledgeEngineInstall,
} from './knowledge-engine-marketplace';
import { EngineCapabilityBadges, EngineIcon } from './EngineSummary';

const KNOWLEDGE_ENGINE_MARKETPLACE_URL = spaceLink(
  'https://space.langbot.app/market?type=plugin&component=KnowledgeEngine',
  'knowledge_gallery',
);

function installErrorMessage(
  error: unknown,
  t: ReturnType<typeof useTranslation>['t'],
) {
  if (error instanceof KnowledgeEngineMarketplaceError) {
    if (error.code === 'version-unavailable') {
      return t('knowledge.engineVersionUnavailable');
    }
    if (error.code === 'install-timeout') {
      return t('knowledge.engineInstallTimeout');
    }
    return t('knowledge.engineRegistrationTimeout');
  }
  return knowledgeErrorMessage(error) || t('knowledge.engineInstallFailed');
}

export default function KnowledgeEngineGallery({
  engines,
  value,
  loading = false,
  installScope,
  onRefresh,
  onValueChange,
  onInstalled,
  children,
}: {
  engines: KnowledgeEngine[];
  value: string;
  loading?: boolean;
  installScope: string;
  onRefresh: () => void;
  onValueChange: (value: string) => void;
  onInstalled: (engine: KnowledgeEngine) => void;
  /** Options of the selected engine, shown right below the installed ones. */
  children?: ReactNode;
}) {
  const { t } = useTranslation();
  const { addTask, tasks } = usePluginInstallTasks();
  const [marketplaceEngines, setMarketplaceEngines] = useState<PluginV4[]>([]);
  const [installedPluginIds, setInstalledPluginIds] = useState<string[]>([]);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogError, setCatalogError] = useState(false);
  const [pendingInstall, setPendingInstall] = useState(() =>
    readPendingKnowledgeEngineInstall(installScope),
  );
  const [installedLabel, setInstalledLabel] = useState<string | null>(null);
  const [installError, setInstallError] = useState<string | null>(null);
  const [installingPluginId, setInstallingPluginId] = useState<string | null>(
    null,
  );
  const activeInstallRef = useRef(false);
  const resumedTaskRef = useRef<number | null>(null);
  const mountedRef = useRef(true);

  const loadCatalog = useCallback(async () => {
    setCatalogLoading(true);
    setCatalogError(false);
    try {
      const catalog = await loadKnowledgeEngineCatalog();
      if (!mountedRef.current) return;
      setMarketplaceEngines(catalog.marketplaceEngines);
      setInstalledPluginIds(catalog.installedPluginIds);
    } catch (error) {
      console.error('Failed to load KnowledgeEngine catalog', error);
      if (mountedRef.current) setCatalogError(true);
    } finally {
      if (mountedRef.current) setCatalogLoading(false);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    void loadCatalog();
  }, [loadCatalog]);

  useEffect(() => {
    const syncPendingInstall = () =>
      setPendingInstall(readPendingKnowledgeEngineInstall(installScope));
    syncPendingInstall();
    return subscribePendingKnowledgeEngineInstall(
      installScope,
      syncPendingInstall,
    );
  }, [installScope]);

  useEffect(() => {
    if (
      !pendingInstall ||
      activeInstallRef.current ||
      resumedTaskRef.current === pendingInstall.taskId
    ) {
      return;
    }

    resumedTaskRef.current = pendingInstall.taskId;
    void resumePendingKnowledgeEngineInstall(installScope)
      .then(async (engine) => {
        if (!engine || !mountedRef.current) return;
        onInstalled(engine);
        await loadCatalog();
        setInstalledLabel(pendingInstall.pluginLabel);
      })
      .catch((error) => {
        if (!mountedRef.current) return;
        const message = installErrorMessage(error, t);
        setInstallError(message);
      })
      .finally(() => {
        if (!mountedRef.current) return;
        const current = readPendingKnowledgeEngineInstall(installScope);
        if (!current) resumedTaskRef.current = null;
        setPendingInstall(current);
      });
  }, [installScope, loadCatalog, onInstalled, pendingInstall, t]);

  const marketplaceOptions = useMemo(
    () =>
      marketplaceEngines.filter((plugin) => {
        const pluginId = knowledgeEnginePluginId(plugin);
        if (installedPluginIds.includes(pluginId)) return false;
        return !engines.some((engine) => engine.plugin_id === pluginId);
      }),
    [engines, installedPluginIds, marketplaceEngines],
  );

  // Installed plugins do not always register an engine (e.g. disabled).
  // Let the user open the existing extension without losing the draft.
  const unavailable = marketplaceEngines.filter((plugin) => {
    const id = knowledgeEnginePluginId(plugin);
    return (
      installedPluginIds.includes(id) &&
      !engines.some((engine) => engine.plugin_id === id)
    );
  });
  const activePluginId = pendingInstall?.pluginId ?? installingPluginId;
  const activeTask = pendingInstall
    ? tasks.find((task) => task.taskId === pendingInstall.taskId)
    : undefined;
  const installProgress = activePluginId
    ? activeTask
      ? activeTask.stage === InstallStage.DONE
        ? 95
        : Math.max(5, activeTask.overallProgress)
      : 5
    : 0;

  const handleValueChange = useCallback(
    (nextValue: string) => {
      setInstalledLabel(null);
      setInstallError(null);
      onValueChange(nextValue);
    },
    [onValueChange],
  );

  const handleInstall = useCallback(
    async (plugin: PluginV4) => {
      const pluginId = knowledgeEnginePluginId(plugin);
      if (pendingInstall || installingPluginId) return;

      activeInstallRef.current = true;
      setInstallingPluginId(pluginId);
      setInstalledLabel(null);
      setInstallError(null);
      try {
        const installed = await installMarketplaceKnowledgeEngine(plugin, {
          scope: installScope,
          onTaskCreated: (taskId) =>
            addTask({
              taskId,
              pluginName: knowledgeEnginePluginId(plugin),
              source: 'marketplace',
              extensionType: 'plugin',
            }),
        });
        onInstalled(installed);
        await loadCatalog();
        setInstalledLabel(extractI18nObject(plugin.label) || plugin.name);
      } catch (error) {
        const message = installErrorMessage(error, t);
        setInstallError(message);
        const current = readPendingKnowledgeEngineInstall(installScope);
        if (current) resumedTaskRef.current = current.taskId;
      } finally {
        activeInstallRef.current = false;
        const current = readPendingKnowledgeEngineInstall(installScope);
        setPendingInstall(current);
        if (!current) setInstallingPluginId(null);
      }
    },
    [
      addTask,
      installScope,
      installingPluginId,
      loadCatalog,
      onInstalled,
      pendingInstall,
      t,
    ],
  );

  const cardClass =
    'group flex min-h-28 min-w-0 items-center gap-4 rounded-(--lb-radius-card) bg-muted/60 p-4 text-left transition-colors';

  return (
    <div className="space-y-8">
      <section className="space-y-3" data-engine-group="installed">
        <div className="flex items-center gap-3">
          <h3 className="text-sm font-semibold">
            {t('knowledge.installedEngines')}
          </h3>
          <span className="text-xs tabular-nums text-muted-foreground">
            {engines.length + unavailable.length}
          </span>
          {unavailable.length > 0 && (
            <button
              type="button"
              disabled={loading || !!activePluginId}
              className="ml-auto cursor-pointer text-sm font-medium text-(--lb-link) hover:underline disabled:opacity-60"
              onClick={onRefresh}
            >
              {t(loading ? 'common.loading' : 'common.refresh')}
            </button>
          )}
        </div>
        {unavailable.map((plugin) => {
          const id = knowledgeEnginePluginId(plugin);
          return (
            <div
              key={id}
              className="flex flex-wrap items-center justify-between gap-2 rounded-(--lb-radius-card) bg-amber-500/10 p-4 text-sm text-amber-950 dark:text-amber-100"
            >
              <span className="font-medium wrap-anywhere">
                {t('knowledge.engineUnavailable', {
                  engine: extractI18nObject(plugin.label) || plugin.name,
                })}
              </span>
              <Link
                target="_blank"
                rel="noopener noreferrer"
                to={`/home/extensions?id=${encodeURIComponent(id)}`}
                className="inline-flex items-center gap-1 underline underline-offset-4"
              >
                {t('market.viewDetails')}
                <ExternalLink className="size-3.5" />
              </Link>
              <p className="w-full">{t('knowledge.engineRecovery')}</p>
            </div>
          );
        })}
        {installedLabel && (
          <p
            role="status"
            className="flex items-start gap-1.5 text-sm wrap-anywhere text-emerald-700 dark:text-emerald-400"
          >
            <Check className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            {t('knowledge.engineInstallSuccess', { engine: installedLabel })}
          </p>
        )}
        {engines.length === 0 ? (
          unavailable.length ? null : (
            <p
              role="status"
              className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-4 text-center text-sm text-amber-950 dark:text-amber-100"
            >
              {loading
                ? t('common.loading')
                : t('knowledge.noInstalledEngines')}
            </p>
          )
        ) : (
          <div
            role="radiogroup"
            aria-label={t('knowledge.knowledgeEngine')}
            className="grid grid-cols-1 gap-3 @2xl/flow:grid-cols-2"
          >
            {engines.map((engine) => {
              const selected = engine.plugin_id === value;
              const description = engine.description
                ? extractI18nObject(engine.description)
                : '';
              return (
                <button
                  key={engine.plugin_id}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  data-engine={engine.plugin_id}
                  onClick={() => handleValueChange(engine.plugin_id)}
                  className={cn(
                    cardClass,
                    'cursor-pointer items-start focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring',
                    selected
                      ? 'inset-ring inset-ring-ring bg-(--lb-selection) shadow-(--lb-shadow-selected-card)'
                      : 'inset-ring inset-ring-border hover:bg-muted hover:inset-ring-muted-foreground/50',
                  )}
                >
                  <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-muted">
                    <EngineIcon
                      pluginId={engine.plugin_id}
                      className="size-8"
                    />
                  </span>
                  <span className="min-w-0 flex-1 space-y-2">
                    <span className="block text-sm font-semibold wrap-anywhere">
                      {extractI18nObject(engine.name) || engine.plugin_id}
                    </span>
                    {description && (
                      <span className="line-clamp-2 text-sm leading-5 text-muted-foreground">
                        {description}
                      </span>
                    )}
                    <EngineCapabilityBadges
                      capabilities={engine.capabilities}
                    />
                  </span>
                  {selected ? (
                    <Check className="size-4 shrink-0 text-(--lb-link)" />
                  ) : (
                    <ChevronRight className="size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5 group-hover:text-(--lb-link)" />
                  )}
                </button>
              );
            })}
          </div>
        )}
      </section>

      {children}

      <section className="space-y-3" data-engine-group="marketplace">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <div className="flex min-w-0 items-center gap-3 wrap-anywhere">
            <h3 className="text-sm font-semibold">
              {t('knowledge.marketplaceEngines')}
            </h3>
            {marketplaceOptions.length > 0 && (
              <span className="text-xs tabular-nums text-muted-foreground">
                {marketplaceOptions.length}
              </span>
            )}
          </div>
          <a
            href={KNOWLEDGE_ENGINE_MARKETPLACE_URL}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 text-xs wrap-anywhere font-medium text-muted-foreground hover:text-foreground"
          >
            {t('knowledge.viewMarketplace')}
            <ExternalLink className="size-3" aria-hidden="true" />
          </a>
        </div>
        {catalogLoading && marketplaceOptions.length === 0 ? (
          <p className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
            {t('knowledge.loadingEngineCatalog')}
          </p>
        ) : catalogError ? (
          <p className="text-sm text-destructive">
            {t('knowledge.engineCatalogUnavailable')}{' '}
            <button
              type="button"
              className="font-medium underline underline-offset-4"
              onClick={() => void loadCatalog()}
            >
              {t('common.retry')}
            </button>
          </p>
        ) : marketplaceOptions.length > 0 ? (
          <div className="grid grid-cols-1 gap-3 @2xl/flow:grid-cols-2">
            {marketplaceOptions.map((plugin) => {
              const pluginId = knowledgeEnginePluginId(plugin);
              const pluginLabel =
                extractI18nObject(plugin.label) || plugin.name;
              const description =
                extractI18nObject(plugin.description) || pluginId;
              return (
                <div
                  key={pluginId}
                  data-engine={pluginId}
                  className={cardClass}
                >
                  <EngineIcon
                    marketplaceURL={getCloudServiceClientSync().resolveMarketplaceIconURL(
                      plugin.type,
                      plugin.author,
                      plugin.name,
                      plugin.icon,
                    )}
                    className="size-10 rounded-xl bg-muted p-1.5"
                  />
                  <span className="min-w-0 flex-1">
                    <span className="block text-sm font-semibold wrap-anywhere">
                      {pluginLabel}
                    </span>
                    <span className="mt-1 line-clamp-2 text-sm leading-5 text-muted-foreground">
                      {description}
                    </span>
                  </span>
                  <MarketplaceInstallButton
                    installing={activePluginId === pluginId}
                    progress={installProgress}
                    disabled={
                      activePluginId !== null && activePluginId !== pluginId
                    }
                    label={`${t('plugins.install')} ${pluginLabel}`}
                    onInstall={() => void handleInstall(plugin)}
                  />
                </div>
              );
            })}
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">
            {t('knowledge.noMarketplaceEngines')}
          </p>
        )}
        {installError && (
          <p role="alert" className="text-sm text-destructive">
            {installError}
          </p>
        )}
      </section>
    </div>
  );
}
