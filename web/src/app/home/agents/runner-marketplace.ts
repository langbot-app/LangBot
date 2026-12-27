import { httpClient } from '@/app/infra/http/HttpClient';
import { getCloudServiceClient } from '@/app/infra/http';
import { getActiveWorkspaceUuid } from '@/app/infra/http/workspaceContext';
import type { IDynamicFormItemOption } from '@/app/infra/entities/form/dynamic';
import type { PipelineConfigTab } from '@/app/infra/entities/pipeline';
import {
  installableVersion,
  supportsRunnerUsage,
  type PluginV4,
  type RunnerUsage,
} from '@/app/infra/entities/plugin';
import type {
  AsyncTask,
  CommandProcessorDescriptor,
  RunnerDescriptor,
  ParserInfo,
} from '@/app/infra/entities/api';
import type { I18nObject } from '@/app/infra/entities/common';

export const RUNNER_COMPONENT_FILTER = 'Runner';
export const COMMAND_COMPONENT_FILTER = 'Command';

/** Catalog usage: Runner usages and other plugin components with inline installation. */
export type CatalogUsage = RunnerUsage | 'command' | 'parser';

const RUNNER_CATALOG_PAGE_SIZE = 100;
const RUNNER_INSTALL_TIMEOUT_MS = 120_000;
const RUNNER_REGISTRATION_TIMEOUT_MS = 60_000;
const RUNNER_INSTALL_INTENT_KEY_PREFIX = 'langbot-runner-install';
const RUNNER_INSTALL_INTENT_EVENT = 'langbot-runner-install-change';

export type RunnerMarketplaceErrorCode =
  'version-unavailable' | 'install-timeout' | 'registration-timeout';

export class RunnerMarketplaceError extends Error {
  constructor(public readonly code: RunnerMarketplaceErrorCode) {
    super(code);
    this.name = 'RunnerMarketplaceError';
  }
}

export interface RunnerCatalog {
  marketplaceRunners: PluginV4[];
  installedPluginIds: string[];
  installedPluginDescriptions: Record<string, I18nObject>;
  installedPluginLabels: Record<string, I18nObject>;
}

export interface InstalledRunner {
  configTab: PipelineConfigTab;
  runner: IDynamicFormItemOption;
}

export interface PendingRunnerInstall {
  taskId: number;
  pluginId: string;
  pluginAuthor: string;
  pluginName: string;
  pluginLabel: string;
  scope: string;
  startedAt: number;
  autoConfirmPermissions?: boolean;
}

interface InstallRunnerOptions {
  scope: string;
  autoConfirmPermissions?: boolean;
  onTaskCreated?: (taskId: number) => void;
  onProgress?: (task: AsyncTask) => void;
}

function wait(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function getErrorMessage(error: unknown): string {
  if (error && typeof error === 'object') {
    const value = error as { msg?: string; message?: string };
    return value.msg || value.message || '';
  }
  return typeof error === 'string' ? error : '';
}

export function marketplacePluginId(plugin: Pick<PluginV4, 'author' | 'name'>) {
  return `${plugin.author}/${plugin.name}`;
}

export function runnerPluginPrefix(plugin: Pick<PluginV4, 'author' | 'name'>) {
  return `plugin:${plugin.author}/${plugin.name}/`;
}

function installIntentStorageKey(scope: string) {
  return `${RUNNER_INSTALL_INTENT_KEY_PREFIX}:${getActiveWorkspaceUuid() || 'default'}:${scope}`;
}

function emitInstallIntentChange(scope: string) {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(
    new CustomEvent(RUNNER_INSTALL_INTENT_EVENT, { detail: { scope } }),
  );
}

export function readPendingRunnerInstall(
  scope: string,
): PendingRunnerInstall | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = sessionStorage.getItem(installIntentStorageKey(scope));
    if (!raw) return null;
    const value = JSON.parse(raw) as Partial<PendingRunnerInstall>;
    if (
      value.scope !== scope ||
      typeof value.taskId !== 'number' ||
      typeof value.pluginId !== 'string' ||
      typeof value.pluginAuthor !== 'string' ||
      typeof value.pluginName !== 'string' ||
      typeof value.pluginLabel !== 'string' ||
      typeof value.startedAt !== 'number'
    ) {
      sessionStorage.removeItem(installIntentStorageKey(scope));
      return null;
    }
    return value as PendingRunnerInstall;
  } catch {
    return null;
  }
}

function writePendingRunnerInstall(intent: PendingRunnerInstall) {
  if (typeof window === 'undefined') return;
  sessionStorage.setItem(
    installIntentStorageKey(intent.scope),
    JSON.stringify(intent),
  );
  emitInstallIntentChange(intent.scope);
}

export function clearPendingRunnerInstall(scope: string, taskId?: number) {
  if (typeof window === 'undefined') return;
  const current = readPendingRunnerInstall(scope);
  if (taskId !== undefined && current?.taskId !== taskId) return;
  sessionStorage.removeItem(installIntentStorageKey(scope));
  emitInstallIntentChange(scope);
}

export function subscribePendingRunnerInstall(
  scope: string,
  listener: () => void,
) {
  if (typeof window === 'undefined') return () => undefined;
  const handleChange = (event: Event) => {
    const detail = (event as CustomEvent<{ scope?: string }>).detail;
    if (detail?.scope === scope) listener();
  };
  window.addEventListener(RUNNER_INSTALL_INTENT_EVENT, handleChange);
  return () =>
    window.removeEventListener(RUNNER_INSTALL_INTENT_EVENT, handleChange);
}

export async function loadRunnerCatalog(
  usage: CatalogUsage,
): Promise<RunnerCatalog> {
  const cloudClient = await getCloudServiceClient();
  const runnerUsage =
    usage === 'command' || usage === 'parser' ? undefined : usage;
  const componentFilter =
    usage === 'parser'
      ? 'Parser'
      : usage === 'command'
        ? COMMAND_COMPONENT_FILTER
        : RUNNER_COMPONENT_FILTER;
  const [firstSearchResult, recommendationResult, installedResult] =
    await Promise.all([
      cloudClient.searchMarketplaceExtensions({
        query: '',
        page: 1,
        page_size: RUNNER_CATALOG_PAGE_SIZE,
        type_filter: 'plugin',
        component_filter: componentFilter,
        runner_usage: runnerUsage,
      }),
      cloudClient.getRecommendationLists().catch(() => ({ lists: [] })),
      httpClient.getPlugins().catch(() => ({ plugins: [] })),
    ]);

  const remainingPageCount = Math.max(
    0,
    Math.ceil((firstSearchResult.total || 0) / RUNNER_CATALOG_PAGE_SIZE) - 1,
  );
  const remainingResults = await Promise.all(
    Array.from({ length: remainingPageCount }, (_, index) =>
      cloudClient.searchMarketplaceExtensions({
        query: '',
        page: index + 2,
        page_size: RUNNER_CATALOG_PAGE_SIZE,
        type_filter: 'plugin',
        component_filter: componentFilter,
        runner_usage: runnerUsage,
      }),
    ),
  );
  const catalogPlugins = [
    ...(firstSearchResult.plugins || []),
    ...remainingResults.flatMap((result) => result.plugins || []),
  ];

  const recommendationOrder = new Map<string, number>();
  let nextOrder = 0;
  for (const list of recommendationResult.lists || []) {
    for (const plugin of list.plugins || []) {
      if (!plugin.components?.[componentFilter]) continue;
      const id = marketplacePluginId(plugin);
      if (!recommendationOrder.has(id)) {
        recommendationOrder.set(id, nextOrder);
        nextOrder += 1;
      }
    }
  }

  const marketplaceRunners = catalogPlugins
    .filter((plugin) =>
      runnerUsage
        ? supportsRunnerUsage(plugin, runnerUsage)
        : Boolean(plugin.components?.[componentFilter]),
    )
    .sort((left, right) => {
      const leftOrder = recommendationOrder.get(marketplacePluginId(left));
      const rightOrder = recommendationOrder.get(marketplacePluginId(right));
      if (leftOrder !== undefined && rightOrder !== undefined) {
        return leftOrder - rightOrder;
      }
      if (leftOrder !== undefined) return -1;
      if (rightOrder !== undefined) return 1;
      return right.install_count - left.install_count;
    });

  const installedPluginDescriptions: Record<string, I18nObject> = {};
  const installedPluginLabels: Record<string, I18nObject> = {};
  const installedPluginIds = installedResult.plugins.map((plugin) => {
    const metadata = plugin.manifest.manifest.metadata;
    const pluginId = `${metadata.author ?? ''}/${metadata.name}`;
    if (metadata.description) {
      installedPluginDescriptions[pluginId] = metadata.description;
    }
    if (metadata.label) {
      installedPluginLabels[pluginId] = metadata.label;
    }
    return pluginId;
  });

  return {
    marketplaceRunners,
    installedPluginIds,
    installedPluginDescriptions,
    installedPluginLabels,
  };
}

export async function installMarketplaceRunner(
  plugin: PluginV4,
  options: InstallRunnerOptions,
): Promise<InstalledRunner> {
  const pending = await startRunnerInstall(plugin, options);
  return finishRunnerInstall(pending, options.onProgress);
}

async function startRunnerInstall(
  plugin: PluginV4,
  options: InstallRunnerOptions,
): Promise<PendingRunnerInstall> {
  const version = installableVersion(plugin);
  if (!version) {
    throw new RunnerMarketplaceError('version-unavailable');
  }

  const { task_id: taskId } = await httpClient.installPluginFromMarketplace(
    plugin.author,
    plugin.name,
    version,
    options.autoConfirmPermissions,
  );
  const pending: PendingRunnerInstall = {
    taskId,
    pluginId: marketplacePluginId(plugin),
    pluginAuthor: plugin.author,
    pluginName: plugin.name,
    pluginLabel: extractPluginLabel(plugin),
    scope: options.scope,
    startedAt: Date.now(),
    autoConfirmPermissions: options.autoConfirmPermissions,
  };
  writePendingRunnerInstall(pending);
  options.onTaskCreated?.(taskId);
  return pending;
}

function extractPluginLabel(plugin: PluginV4) {
  const label = plugin.label;
  if (typeof label === 'string') return label || plugin.name;
  if (label && typeof label === 'object') {
    const localized = Object.values(label).find(
      (value): value is string => typeof value === 'string' && value.length > 0,
    );
    if (localized) return localized;
  }
  return plugin.name;
}

async function finishRunnerInstall(
  pending: PendingRunnerInstall,
  onProgress?: (task: AsyncTask) => void,
): Promise<InstalledRunner> {
  await waitForRunnerInstall(pending, onProgress);
  return waitForRunnerRegistration(pending);
}

async function waitForRunnerInstall(
  pending: PendingRunnerInstall,
  onProgress?: (task: AsyncTask) => void,
) {
  // A refreshed page receives a fresh observation window. The backend task is
  // authoritative; `startedAt` is display metadata, not a reason to abandon a
  // still-running installation immediately after recovery.
  const installDeadline = Date.now() + RUNNER_INSTALL_TIMEOUT_MS;
  let installCompleted = false;
  while (true) {
    const task = await httpClient.getAsyncTask(pending.taskId);
    onProgress?.(task);
    if (task.runtime.done) {
      if (task.runtime.exception) {
        clearPendingRunnerInstall(pending.scope, pending.taskId);
        throw new Error(task.runtime.exception);
      }
      installCompleted = true;
      break;
    }
    if (Date.now() >= installDeadline) break;
    await wait(1000);
  }
  if (!installCompleted) {
    throw new RunnerMarketplaceError('install-timeout');
  }
}

async function waitForRunnerRegistration(
  pending: PendingRunnerInstall,
): Promise<InstalledRunner> {
  const registrationDeadline = Date.now() + RUNNER_REGISTRATION_TIMEOUT_MS;
  const prefix = runnerPluginPrefix({
    author: pending.pluginAuthor,
    name: pending.pluginName,
  });
  while (Date.now() < registrationDeadline) {
    const metadata = await httpClient.getGeneralPipelineMetadata();
    const configTab = metadata.configs.find((config) => config.name === 'ai');
    const runnerStage = configTab?.stages.find(
      (stage) => stage.name === 'runner',
    );
    const runnerOptions =
      runnerStage?.config.find((item) => item.name === 'id')?.options ?? [];
    const pluginRunnerOptions = runnerOptions.filter((option) =>
      option.name.startsWith(prefix),
    );
    const runner =
      pluginRunnerOptions.find((option) => option.name.endsWith('/default')) ??
      pluginRunnerOptions[0];

    if (configTab && runner) {
      clearPendingRunnerInstall(pending.scope, pending.taskId);
      return { configTab, runner };
    }
    await wait(1000);
  }

  clearPendingRunnerInstall(pending.scope, pending.taskId);
  throw new RunnerMarketplaceError('registration-timeout');
}

export async function resumePendingRunnerInstall(
  scope: string,
  onProgress?: (task: AsyncTask) => void,
): Promise<InstalledRunner | null> {
  const pending = readPendingRunnerInstall(scope);
  if (!pending) return null;
  return finishRunnerInstall(pending, onProgress);
}

export async function installMarketplaceEventProcessor(
  plugin: PluginV4,
  options: InstallRunnerOptions,
): Promise<RunnerDescriptor> {
  const pending = await startRunnerInstall(plugin, options);
  return finishEventProcessorInstall(pending, options.onProgress);
}

export async function resumePendingEventProcessorInstall(
  scope: string,
): Promise<RunnerDescriptor | null> {
  const pending = readPendingRunnerInstall(scope);
  return pending ? finishEventProcessorInstall(pending) : null;
}

async function finishEventProcessorInstall(
  pending: PendingRunnerInstall,
  onProgress?: (task: AsyncTask) => void,
): Promise<RunnerDescriptor> {
  await waitForRunnerInstall(pending, onProgress);
  const deadline = Date.now() + RUNNER_REGISTRATION_TIMEOUT_MS;
  while (Date.now() < deadline) {
    const metadata = await httpClient.getAgentMetadata();
    // Only the event registry is authoritative; Agent-only Runners are invalid.
    const candidates = (metadata.event_processors ?? []).filter(
      (component) =>
        component.plugin_author === pending.pluginAuthor &&
        component.plugin_name === pending.pluginName,
    );
    const component =
      candidates.find((component) => component.id.endsWith('/default')) ??
      candidates[0];
    if (component) {
      clearPendingRunnerInstall(pending.scope, pending.taskId);
      return component;
    }
    await wait(1000);
  }
  clearPendingRunnerInstall(pending.scope, pending.taskId);
  throw new RunnerMarketplaceError('registration-timeout');
}

export async function installMarketplaceCommandProcessor(
  plugin: PluginV4,
  options: InstallRunnerOptions,
): Promise<CommandProcessorDescriptor> {
  const pending = await startRunnerInstall(plugin, options);
  return finishCommandProcessorInstall(pending, options.onProgress);
}

export async function resumePendingCommandProcessorInstall(
  scope: string,
): Promise<CommandProcessorDescriptor | null> {
  const pending = readPendingRunnerInstall(scope);
  return pending ? finishCommandProcessorInstall(pending) : null;
}

async function finishCommandProcessorInstall(
  pending: PendingRunnerInstall,
  onProgress?: (task: AsyncTask) => void,
): Promise<CommandProcessorDescriptor> {
  await waitForRunnerInstall(pending, onProgress);
  const deadline = Date.now() + RUNNER_REGISTRATION_TIMEOUT_MS;
  while (Date.now() < deadline) {
    const metadata = await httpClient.getAgentMetadata();
    // Commands are usable once the Host lists the plugin's Command components.
    const component = (metadata.command_processors ?? []).find(
      (item) => item.plugin_id === pending.pluginId,
    );
    if (component) {
      clearPendingRunnerInstall(pending.scope, pending.taskId);
      return component;
    }
    await wait(1000);
  }
  clearPendingRunnerInstall(pending.scope, pending.taskId);
  throw new RunnerMarketplaceError('registration-timeout');
}

export async function installMarketplaceParser(
  plugin: PluginV4,
  options: InstallRunnerOptions,
) {
  return finishParserInstall(await startRunnerInstall(plugin, options));
}

export async function resumePendingParserInstall(scope: string) {
  const pending = readPendingRunnerInstall(scope);
  return pending ? finishParserInstall(pending) : null;
}

async function finishParserInstall(
  pending: PendingRunnerInstall,
): Promise<ParserInfo> {
  await waitForRunnerInstall(pending);
  const deadline = Date.now() + RUNNER_REGISTRATION_TIMEOUT_MS;
  while (Date.now() < deadline) {
    // Check registration independently of the file's MIME type.
    const { parsers } = await httpClient.listParsers();
    const parser = parsers.find((item) => item.plugin_id === pending.pluginId);
    if (parser) {
      clearPendingRunnerInstall(pending.scope, pending.taskId);
      return parser;
    }
    await wait(1000);
  }
  clearPendingRunnerInstall(pending.scope, pending.taskId);
  throw new RunnerMarketplaceError('registration-timeout');
}

/** Component kinds a bot enables per plugin: commands and chat event hooks. */
export const BOT_PLUGIN_COMPONENT_FILTERS = ['Command', 'EventListener'];

async function searchAllMarketplacePlugins(componentFilter: string) {
  const cloudClient = await getCloudServiceClient();
  const search = (page: number) =>
    cloudClient.searchMarketplaceExtensions({
      query: '',
      page,
      page_size: RUNNER_CATALOG_PAGE_SIZE,
      type_filter: 'plugin',
      component_filter: componentFilter,
    });
  const first = await search(1);
  const pageCount = Math.ceil((first.total || 0) / RUNNER_CATALOG_PAGE_SIZE);
  const rest = await Promise.all(
    Array.from({ length: Math.max(0, pageCount - 1) }, (_, index) =>
      search(index + 2),
    ),
  );
  return [first, ...rest].flatMap((result) => result.plugins || []);
}

/**
 * Marketplace plugins that provide commands or chat event hooks, most
 * installed first.
 */
export async function loadBotPluginCatalog(): Promise<PluginV4[]> {
  const results = await Promise.all(
    BOT_PLUGIN_COMPONENT_FILTERS.map(searchAllMarketplacePlugins),
  );
  const byId = new Map<string, PluginV4>();
  for (const plugin of results.flat()) {
    if (!BOT_PLUGIN_COMPONENT_FILTERS.some((kind) => plugin.components?.[kind]))
      continue;
    byId.set(marketplacePluginId(plugin), plugin);
  }
  return [...byId.values()].sort(
    (left, right) => right.install_count - left.install_count,
  );
}

/**
 * Install a marketplace plugin and wait until it is running, so its commands
 * and hooks are registered when the caller enables it.
 */
export async function installMarketplaceBotPlugin(
  plugin: PluginV4,
  options: InstallRunnerOptions,
): Promise<void> {
  const pending = await startRunnerInstall(plugin, options);
  await waitForRunnerInstall(pending, options.onProgress);
  const deadline = Date.now() + RUNNER_REGISTRATION_TIMEOUT_MS;
  try {
    while (Date.now() < deadline) {
      try {
        const { plugin: installed } = await httpClient.getPlugin(
          pending.pluginAuthor,
          pending.pluginName,
        );
        if (installed.status === 'initialized') return;
      } catch {
        // Restarting after install; keep polling.
      }
      await wait(1000);
    }
    throw new RunnerMarketplaceError('registration-timeout');
  } finally {
    clearPendingRunnerInstall(pending.scope, pending.taskId);
  }
}
