import { isRuntimeRunnerId } from '@/app/home/pipelines/pipeline-config-safety';
import { spaceLink } from '@/lib/space-link';
import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Bot,
  FileText,
  Puzzle,
  SquareTerminal,
  ExternalLink,
  Loader2,
  Store,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';

import { getCloudServiceClientSync, httpClient } from '@/app/infra/http';
import { useInstalledPluginIcon } from '@/app/infra/hooks/useInstalledPluginIcon';
import type { I18nObject } from '@/app/infra/entities/common';
import type { IDynamicFormItemOption } from '@/app/infra/entities/form/dynamic';
import type { PluginV4 } from '@/app/infra/entities/plugin';
import type {
  CommandProcessorDescriptor,
  RunnerDescriptor,
  ParserInfo,
} from '@/app/infra/entities/api';
import {
  RunnerMarketplaceError,
  getErrorMessage,
  installMarketplaceRunner,
  installMarketplaceParser,
  resumePendingParserInstall,
  installMarketplaceEventProcessor,
  installMarketplaceCommandProcessor,
  resumePendingEventProcessorInstall,
  resumePendingCommandProcessorInstall,
  loadRunnerCatalog,
  marketplacePluginId,
  runnerPluginPrefix,
  readPendingRunnerInstall,
  subscribePendingRunnerInstall,
  type CatalogUsage,
  type RunnerCatalog,
  type InstalledRunner,
} from '@/app/home/agents/runner-marketplace';
import {
  InstallStage,
  usePluginInstallTasks,
} from '@/app/home/plugins/components/plugin-install-task';
import MarketplaceInstallButton from '@/app/home/components/MarketplaceInstallButton';
import { extractI18nObject } from '@/i18n/I18nProvider';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectSeparator,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

function installErrorMessage(
  error: unknown,
  t: ReturnType<typeof useTranslation>['t'],
  usage: CatalogUsage = 'agent',
) {
  if (usage === 'parser') {
    if (error instanceof RunnerMarketplaceError) {
      if (error.code === 'version-unavailable')
        return t('knowledge.engineVersionUnavailable');
      if (error.code === 'install-timeout')
        return t('knowledge.engineInstallTimeout');
      return t('knowledge.parserNotReady');
    }
    return getErrorMessage(error) || t('knowledge.parserInstallFailed');
  }
  const scope =
    usage === 'command' ? 'agents.commandProcessor' : 'wizard.aiEngine';
  if (error instanceof RunnerMarketplaceError) {
    if (error.code === 'version-unavailable') {
      return t('wizard.aiEngine.versionUnavailable');
    }
    if (error.code === 'install-timeout') {
      return t(`${scope}.installTimeout`);
    }
    return t(`${scope}.registrationTimeout`);
  }
  return getErrorMessage(error) || t(`${scope}.installFailed`);
}

type RunnerOption = IDynamicFormItemOption & {
  description?: string | I18nObject;
  iconPluginId?: string | null;
};

function useRunnerIcon(option: RunnerOption) {
  const pluginId = option.iconPluginId ?? runnerPluginId(option.name);
  const [author, name] = (pluginId ?? '').split('/');
  return useInstalledPluginIcon(author, name);
}

function usageIcon(usage: CatalogUsage) {
  if (usage === 'parser') return FileText;
  return usage === 'command'
    ? SquareTerminal
    : usage === 'event'
      ? Puzzle
      : Bot;
}

function SelectIcon({
  url,
  usage,
  compact = false,
}: {
  url: string | null;
  usage: CatalogUsage;
  compact?: boolean;
}) {
  const [failed, setFailed] = useState<string>();
  const Icon = usageIcon(usage);
  return url && url !== failed ? (
    <img
      src={url}
      alt=""
      onError={() => setFailed(url)}
      className={
        compact
          ? 'size-5 shrink-0 rounded object-cover'
          : 'row-span-2 size-7 shrink-0 rounded-md object-cover'
      }
    />
  ) : (
    <Icon
      aria-hidden="true"
      className={
        compact
          ? 'size-4 shrink-0 text-muted-foreground'
          : 'row-span-2 size-5 justify-self-center text-muted-foreground'
      }
    />
  );
}

export function InstalledRunnerContent({
  option,
  usage,
}: {
  option: RunnerOption;
  usage: CatalogUsage;
}) {
  const iconURL = useRunnerIcon(option);

  return (
    <span className="flex min-w-0 items-center gap-2">
      <SelectIcon url={iconURL} usage={usage} compact />
      <span className="truncate">{extractI18nObject(option.label)}</span>
    </span>
  );
}

function InstalledRunnerOptionContent({
  option,
  description,
  usage,
}: {
  option: RunnerOption;
  description: string;
  usage: CatalogUsage;
}) {
  const iconURL = useRunnerIcon(option);

  return (
    <span className="grid w-full min-w-0 grid-cols-[1.75rem_minmax(0,1fr)] items-center gap-x-2 text-left">
      <SelectIcon url={iconURL} usage={usage} />
      <span className="truncate font-medium leading-5">
        {extractI18nObject(option.label)}
      </span>
      <span
        className="truncate text-xs leading-4 text-muted-foreground"
        title={description}
      >
        {description}
      </span>
    </span>
  );
}

function runnerPluginId(optionName: string) {
  return optionName.match(/^plugin:([^/]+\/[^/]+)(?:\/|$)/)?.[1] ?? null;
}

function installedRunnerDescription(
  option: IDynamicFormItemOption,
  marketplaceRunners: PluginV4[],
  installedPluginDescriptions: RunnerCatalog['installedPluginDescriptions'],
) {
  const pluginId = runnerPluginId(option.name);
  if (!pluginId) return option.name;
  const marketplacePlugin = marketplaceRunners.find(
    (plugin) => marketplacePluginId(plugin) === pluginId,
  );
  return (
    (marketplacePlugin?.description
      ? extractI18nObject(marketplacePlugin.description)
      : '') ||
    (installedPluginDescriptions[pluginId]
      ? extractI18nObject(installedPluginDescriptions[pluginId])
      : '') ||
    option.name
  );
}

function MarketplaceRunnerContent({
  usage,
  plugin,
  installing,
  progress,
  installDisabled,
  installLabel,
  onInstall,
}: {
  usage: CatalogUsage;
  plugin: PluginV4;
  installing: boolean;
  progress: number;
  installDisabled: boolean;
  installLabel: string;
  onInstall: () => void;
}) {
  const iconURL = getCloudServiceClientSync().resolveMarketplaceIconURL(
    plugin.type,
    plugin.author,
    plugin.name,
    plugin.icon,
  );
  const description =
    extractI18nObject(plugin.description) || `${plugin.author}/${plugin.name}`;

  return (
    <div className="grid w-full min-w-0 grid-cols-[1.75rem_minmax(0,1fr)_4rem] items-center gap-x-2 rounded-sm px-2 py-1.5 hover:bg-accent focus-within:bg-accent">
      <SelectIcon url={iconURL} usage={usage} />
      <span className="truncate font-medium leading-5">
        {extractI18nObject(plugin.label) || plugin.name}
      </span>
      <MarketplaceInstallButton
        installing={installing}
        progress={progress}
        disabled={installDisabled}
        label={installLabel}
        onInstall={onInstall}
      />
      <span
        className="truncate text-xs leading-4 text-muted-foreground"
        title={description}
      >
        {description}
      </span>
    </div>
  );
}

export default function RunnerSelect({
  options,
  label,
  value,
  onValueChange,
  installScope,
  onInstalled,
  usage = 'agent',
  resumeInstall = true,
  disabled = false,
  onEventProcessorInstalled,
  onCommandProcessorInstalled,
  onParserInstalled,
}: {
  options: RunnerOption[];
  label: string;
  value: string;
  onValueChange: (value: string) => void;
  installScope: string;
  onInstalled?: (installed: InstalledRunner) => void;
  usage?: CatalogUsage;
  resumeInstall?: boolean;
  disabled?: boolean;
  onEventProcessorInstalled?: (component: RunnerDescriptor) => void;
  onParserInstalled?: (parser: ParserInfo) => void;
  onCommandProcessorInstalled?: (component: CommandProcessorDescriptor) => void;
}) {
  const { t } = useTranslation();
  const { addTask, tasks } = usePluginInstallTasks();
  const [marketplaceRunners, setMarketplaceRunners] = useState<PluginV4[]>([]);
  const [installedPluginIds, setInstalledPluginIds] = useState<string[]>([]);
  const [installedPluginDescriptions, setInstalledPluginDescriptions] =
    useState<RunnerCatalog['installedPluginDescriptions']>({});
  const [installedPluginLabels, setInstalledPluginLabels] = useState<
    RunnerCatalog['installedPluginLabels']
  >({});
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogError, setCatalogError] = useState(false);
  const [runnerProblem, setRunnerProblem] = useState<
    'missing' | 'disabled' | 'runtime' | null
  >(null);
  const [diagnosing, setDiagnosing] = useState(false);
  const diagnoseRunner = useCallback(async () => {
    // Parser options already come from the live, format-filtered registry.
    if (usage === 'parser') return null;
    const pluginId = runnerPluginId(value);
    if (!pluginId) return null;
    const status = await httpClient.getPluginSystemStatus();
    if (!status.is_enable || !status.is_connected) return 'runtime' as const;
    const { plugins } = await httpClient.getPlugins();
    const plugin = plugins.find((item) => {
      const metadata = item.manifest.manifest.metadata;
      return `${metadata.author}/${metadata.name}` === pluginId;
    });
    if (!plugin) return 'missing' as const;
    if (!plugin.enabled) return 'disabled' as const;
    return options.some((option) => option.name === value)
      ? null
      : ('missing' as const);
  }, [value, options, usage]);

  useEffect(() => {
    let cancelled = false;
    setRunnerProblem(null);
    setDiagnosing(true);
    void diagnoseRunner()
      .then((problem) => {
        if (!cancelled) setRunnerProblem(problem);
      })
      .catch(() => {
        if (!cancelled) setRunnerProblem('runtime');
      })
      .finally(() => {
        if (!cancelled) setDiagnosing(false);
      });
    return () => {
      cancelled = true;
    };
  }, [diagnoseRunner]);
  const [pendingInstall, setPendingInstall] = useState(() =>
    readPendingRunnerInstall(installScope),
  );
  const [installError, setInstallError] = useState<string | null>(null);
  const [installingPluginId, setInstallingPluginId] = useState<string | null>(
    null,
  );

  const loadCatalog = useCallback(async () => {
    setCatalogLoading(true);
    setCatalogError(false);
    try {
      const catalog = await loadRunnerCatalog(usage);
      setMarketplaceRunners(catalog.marketplaceRunners);
      setInstalledPluginIds(catalog.installedPluginIds);
      setInstalledPluginDescriptions(catalog.installedPluginDescriptions);
      setInstalledPluginLabels(catalog.installedPluginLabels);
    } catch (error) {
      console.error('Failed to load Runner catalog', error);
      setCatalogError(true);
    } finally {
      setCatalogLoading(false);
    }
  }, [usage]);

  useEffect(() => {
    if (
      usage === 'agent' ||
      !resumeInstall ||
      disabled ||
      !readPendingRunnerInstall(installScope)
    )
      return;
    let cancelled = false;
    const resume =
      usage === 'parser'
        ? resumePendingParserInstall(installScope).then((parser) => {
            if (!cancelled && parser) {
              onParserInstalled?.(parser);
              void loadCatalog();
            }
          })
        : usage === 'command'
          ? resumePendingCommandProcessorInstall(installScope).then(
              (component) => {
                if (!cancelled && component) {
                  onCommandProcessorInstalled?.(component);
                  void loadCatalog();
                }
              },
            )
          : resumePendingEventProcessorInstall(installScope).then(
              (component) => {
                if (!cancelled && component) {
                  onEventProcessorInstalled?.(component);
                  void loadCatalog();
                }
              },
            );
    void resume.catch((error) => {
      if (!cancelled) setInstallError(installErrorMessage(error, t, usage));
    });
    return () => {
      cancelled = true;
    };
  }, [
    installScope,
    usage,
    resumeInstall,
    disabled,
    onEventProcessorInstalled,
    onCommandProcessorInstalled,
    onParserInstalled,
    loadCatalog,
    t,
  ]);

  useEffect(() => {
    // A batch has one parser picker per file. Load the market only on demand.
    if (usage !== 'parser') void loadCatalog();
  }, [loadCatalog, usage]);

  useEffect(() => {
    const syncPendingInstall = () =>
      setPendingInstall(readPendingRunnerInstall(installScope));
    syncPendingInstall();
    return subscribePendingRunnerInstall(installScope, syncPendingInstall);
  }, [installScope]);

  const marketplaceOptions = useMemo(
    () =>
      marketplaceRunners.filter((plugin) => {
        const pluginId = marketplacePluginId(plugin);
        if (installedPluginIds.includes(pluginId)) return false;
        return !options.some(
          (option) =>
            option.name === `plugin:${pluginId}` ||
            option.name.startsWith(runnerPluginPrefix(plugin)),
        );
      }),
    [installedPluginIds, marketplaceRunners, options],
  );

  // Command processors are keyed by plugin; show the installed plugin's label.
  const displayOptions = useMemo(
    () =>
      usage === 'command'
        ? options.map((option) => {
            const pluginId = runnerPluginId(option.name);
            const pluginLabel = pluginId && installedPluginLabels[pluginId];
            return pluginLabel ? { ...option, label: pluginLabel } : option;
          })
        : options,
    [installedPluginLabels, options, usage],
  );
  const selectedOption = displayOptions.find((option) => option.name === value);
  const UsageIcon = usageIcon(usage);
  const copy =
    usage === 'parser'
      ? {
          placeholder: 'knowledge.documentsTab.selectParser',
          installed: 'knowledge.installedParsers',
          noInstalled: 'knowledge.noInstalledParsers',
          marketplace: 'knowledge.marketplaceParsers',
          marketUrl: spaceLink(
            'https://space.langbot.app/market?type=plugin&component=Parser',
            'knowledge_form',
          ),
          noMarketplace: 'knowledge.noMarketplaceParsers',
          loadingCatalog: 'knowledge.loadingEngineCatalog',
          catalogUnavailable: 'knowledge.engineCatalogUnavailable',
          diagnosis: 'agents.runnerDiagnosis',
        }
      : usage === 'command'
        ? {
            placeholder: 'agents.commandProcessor.selectPlugin',
            installed: 'plugins.installed',
            noInstalled: 'agents.commandProcessor.noPlugins',
            marketplace: 'plugins.marketplace',
            marketUrl: spaceLink(
              'https://space.langbot.app/market?type=plugin&component=Command',
              'runner_select',
            ),
            noMarketplace: 'agents.commandProcessor.noMarketplace',
            docs: 'agents.commandProcessor.docs',
            docsUrl:
              'https://langbot.app/docs/zh/plugin/dev/components/command',
            loadingCatalog: 'agents.commandProcessor.loadingCatalog',
            catalogUnavailable: 'agents.commandProcessor.catalogUnavailable',
            diagnosis: 'agents.commandProcessor.diagnosis',
          }
        : {
            placeholder:
              usage === 'event'
                ? 'agents.eventProcessor.selectComponent'
                : 'common.select',
            installed:
              usage === 'event'
                ? 'plugins.installed'
                : 'agents.installedRunners',
            noInstalled:
              usage === 'event'
                ? 'agents.eventProcessor.noComponents'
                : 'agents.noInstalledRunners',
            marketplace:
              usage === 'event'
                ? 'plugins.marketplace'
                : 'agents.marketplaceRunners',
            marketUrl: spaceLink(
              `https://space.langbot.app/market?type=plugin&component=Runner&runner_usage=${usage}`,
              'runner_select',
            ),
            noMarketplace: 'wizard.aiEngine.noMarketplaceRunners',
            docs:
              usage === 'event'
                ? 'bots.routingHelp.docs'
                : 'bots.routingHelp.runnerDocs',
            docsUrl: 'https://langbot.app/docs/zh/plugin/dev/components/runner',
            loadingCatalog: 'wizard.aiEngine.loadingCatalog',
            catalogUnavailable: 'wizard.aiEngine.catalogUnavailable',
            diagnosis: 'agents.runnerDiagnosis',
          };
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
      setInstallError(null);
      onValueChange(nextValue);
    },
    [onValueChange],
  );

  const handleInstall = useCallback(
    async (plugin: PluginV4) => {
      const pluginId = marketplacePluginId(plugin);
      if (disabled || pendingInstall || installingPluginId) return;

      setInstallingPluginId(pluginId);
      setInstallError(null);
      try {
        // Inline installs take the shortest path: the member who picks the
        // Runner here also confirms its declared permissions.
        const installOptions = {
          scope: installScope,
          autoConfirmPermissions: true,
          onTaskCreated: (taskId: number) =>
            addTask({
              taskId,
              pluginName: marketplacePluginId(plugin),
              source: 'marketplace',
              extensionType: 'plugin',
            }),
        };
        if (usage === 'parser') {
          onParserInstalled?.(
            await installMarketplaceParser(plugin, installOptions),
          );
        } else if (usage === 'command') {
          onCommandProcessorInstalled?.(
            await installMarketplaceCommandProcessor(plugin, installOptions),
          );
        } else if (usage === 'event') {
          onEventProcessorInstalled?.(
            await installMarketplaceEventProcessor(plugin, installOptions),
          );
        } else {
          onInstalled?.(await installMarketplaceRunner(plugin, installOptions));
        }
        await loadCatalog();
        if (usage !== 'parser')
          toast.success(
            t('agents.runnerInstallSuccess', {
              runner: extractI18nObject(plugin.label) || plugin.name,
            }),
          );
      } catch (error) {
        const message = installErrorMessage(error, t, usage);
        setInstallError(message);
        toast.error(message);
      } finally {
        const current = readPendingRunnerInstall(installScope);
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
      usage,
      disabled,
      onEventProcessorInstalled,
      onCommandProcessorInstalled,
      onParserInstalled,
    ],
  );

  return (
    <div
      className={
        usage === 'parser'
          ? 'w-full min-w-0 space-y-2'
          : 'w-full max-w-[22rem] space-y-2'
      }
    >
      <Select
        disabled={disabled}
        value={value}
        onValueChange={handleValueChange}
        onOpenChange={(open) => {
          if (open && (usage === 'parser' || (catalogError && !catalogLoading)))
            void loadCatalog();
        }}
      >
        <SelectTrigger
          aria-label={label}
          className="w-full bg-[#ffffff] dark:bg-[#2a2a2e]"
        >
          {selectedOption ? (
            <InstalledRunnerContent option={selectedOption} usage={usage} />
          ) : value ? (
            <span className="truncate">{value}</span>
          ) : (
            <SelectValue placeholder={t(copy.placeholder)} />
          )}
        </SelectTrigger>
        <SelectContent className="z-[70] max-h-72 w-[var(--radix-select-trigger-width)] max-w-[calc(100vw-2rem)]">
          <SelectGroup>
            <SelectLabel className="px-2 py-1 text-[11px] font-medium">
              <span className="inline-flex items-center gap-1.5">
                <UsageIcon className="size-3.5" />
                {t(copy.installed)}
              </span>
            </SelectLabel>
            {displayOptions.length > 0 ? (
              displayOptions.map((option) => {
                const description =
                  (typeof option.description === 'string'
                    ? option.description
                    : option.description &&
                      extractI18nObject(option.description)) ||
                  (usage === 'parser' && option.name === 'builtin'
                    ? t('knowledge.documentsTab.builtInParser')
                    : installedRunnerDescription(
                        option,
                        marketplaceRunners,
                        installedPluginDescriptions,
                      ));
                return (
                  <SelectItem
                    key={option.name}
                    value={option.name}
                    className="py-1.5 [&>span:last-child]:min-w-0 [&>span:last-child]:flex-1"
                  >
                    <InstalledRunnerOptionContent
                      option={option}
                      usage={usage}
                      description={description}
                    />
                  </SelectItem>
                );
              })
            ) : (
              <div className="px-2 py-1.5 text-xs text-muted-foreground">
                {t(copy.noInstalled)}
              </div>
            )}
          </SelectGroup>

          <SelectSeparator />

          <SelectGroup>
            <SelectLabel className="flex items-center justify-between gap-2 px-2 py-1 text-[11px] font-medium">
              <span className="inline-flex min-w-0 items-center gap-1.5">
                <Store className="size-3.5" />
                {t(copy.marketplace)}
              </span>
              <a
                href={copy.marketUrl}
                target="_blank"
                rel="noreferrer"
                className="inline-flex shrink-0 items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium text-foreground hover:bg-accent"
                onPointerDown={(event) => event.stopPropagation()}
                onClick={(event) => event.stopPropagation()}
              >
                {t('agents.viewMarketplace')}
                <ExternalLink className="size-3" />
              </a>
            </SelectLabel>
            {catalogLoading && marketplaceOptions.length === 0 ? (
              <div className="flex items-center gap-2 px-2 py-1.5 text-xs text-muted-foreground">
                <Loader2 className="size-3.5 animate-spin" />
                {t(copy.loadingCatalog)}
              </div>
            ) : catalogError ? (
              <div className="px-2 py-1.5 text-xs text-destructive">
                {t(copy.catalogUnavailable)}
              </div>
            ) : marketplaceOptions.length > 0 ? (
              marketplaceOptions.map((plugin) => {
                const pluginId = marketplacePluginId(plugin);
                const pluginLabel =
                  extractI18nObject(plugin.label) || plugin.name;
                return (
                  <MarketplaceRunnerContent
                    key={pluginId}
                    usage={usage}
                    plugin={plugin}
                    installing={activePluginId === pluginId}
                    progress={installProgress}
                    installDisabled={
                      activePluginId !== null && activePluginId !== pluginId
                    }
                    installLabel={`${t('plugins.install')} ${pluginLabel}`}
                    onInstall={() => void handleInstall(plugin)}
                  />
                );
              })
            ) : (
              <div className="px-2 py-1.5 text-xs text-muted-foreground">
                {t(copy.noMarketplace)}
              </div>
            )}
          </SelectGroup>
          {copy.docsUrl && copy.docs && (
            <>
              <SelectSeparator />
              <a
                href={copy.docsUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center gap-2 rounded-sm px-2 py-2 text-xs text-muted-foreground hover:bg-accent hover:text-foreground"
                onPointerDown={(event) => event.stopPropagation()}
                onClick={(event) => event.stopPropagation()}
              >
                {t(copy.docs)}
                <ExternalLink className="size-3" />
              </a>
            </>
          )}
        </SelectContent>
      </Select>
      {isRuntimeRunnerId(value) && !selectedOption && (
        <p role="alert" className="text-xs text-amber-700 dark:text-amber-400">
          {t('agents.selectedRunnerUnavailable')}
        </p>
      )}
      {!diagnosing && runnerProblem && (
        <div
          role="alert"
          className="space-y-1 text-xs text-amber-700 dark:text-amber-400"
        >
          <p>{t(`${copy.diagnosis}.${runnerProblem}`)}</p>
          <a
            href="/home/plugins"
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 underline"
          >
            {t('agents.runnerDiagnosis.repair')}
            <ExternalLink className="size-3" />
          </a>
          <p>{t(`${copy.diagnosis}.draft`)}</p>
        </div>
      )}

      {installError && (
        <p role="alert" className="text-sm text-destructive">
          {installError}
        </p>
      )}
    </div>
  );
}
