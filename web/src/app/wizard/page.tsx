import { spaceLink } from '@/lib/space-link';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { UUID } from 'uuidjs';
import { toast } from 'sonner';
import {
  Bug,
  Blocks,
  Cable,
  Settings2,
  ArrowLeft,
  ArrowRight,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Search,
  Info,
  MessageCircle,
  Loader2,
  ArrowUpRight,
  Download,
  RefreshCw,
  CircleAlert,
  Copy,
  Send,
  ScrollText,
} from 'lucide-react';

import {
  backendClient,
  bootstrapWorkspaceSession,
  getCloudServiceClient,
  getCloudServiceClientSync,
  initializeSystemInfo,
  systemInfo,
  userInfo,
} from '@/app/infra/http';
import { useInstalledPluginIcon } from '@/app/infra/hooks/useInstalledPluginIcon';
import { getActiveWorkspaceUuid } from '@/app/infra/http/workspaceContext';
import { Adapter, Bot, WizardProgress } from '@/app/infra/entities/api';
import { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';
import {
  PipelineConfigTab,
  PipelineConfigStage,
} from '@/app/infra/entities/pipeline';
import {
  DynamicFormItemConfig,
  getDefaultValues,
  parseDynamicFormItemType,
} from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';
import { withNewChatRunnerDefaults } from '@/app/home/pipelines/new-chat-runner-defaults';
import AdapterIcon from '@/app/home/bots/components/bot-form/AdapterIcon';
import { BotLogListComponent } from '@/app/home/bots/components/bot-log/view/BotLogListComponent';
import { extractI18nObject } from '@/i18n/I18nProvider';
import {
  groupByCategory,
  getCategoryLabel,
} from '@/app/infra/entities/adapter-categories';
import { getAdapterDocUrl } from '@/app/infra/entities/adapter-docs';
import i18n from 'i18next';
import { PluginV4 } from '@/app/infra/entities/plugin';
import type { I18nObject } from '@/app/infra/entities/common';
import {
  RunnerMarketplaceError,
  getErrorMessage,
  installMarketplaceRunner,
  loadRunnerCatalog as fetchRunnerCatalog,
  marketplacePluginId,
  readPendingRunnerInstall,
  resumePendingRunnerInstall,
  runnerPluginPrefix,
} from '@/app/home/agents/runner-marketplace';
import {
  LOCAL_AGENT_RUNNER_ID,
  configureLocalAgentPrimaryModel,
  configureExternalRunner,
  ensureHttpBotSigningSecret,
  isRequiredRunnerConfigComplete,
  isWebhookModeEnabled,
} from '@/app/wizard/utils';

import OwnModelSetup, {
  type OwnModelSelection,
} from '@/app/wizard/components/OwnModelSetup';
import {
  WizardNextSteps,
  useAssistantReady,
} from '@/app/wizard/components/onboarding';
import { ScenarioArt } from '@/app/wizard/components/scenario-art';
import { BrandMark } from '@/components/brand-mark';
import { canStartWizard } from '@/app/wizard/access';
import { leaveWizard } from '@/app/wizard/leave';
import { BotProfileCard } from '@/app/wizard/components/bot-profile';
import { WizardTestChat } from './components/wizard-test-chat';
import {
  EXTERNAL_SCENARIO,
  EXPLORE_SCENARIO,
  ScenarioSummaryList,
  StepScenario,
  StepScenarioSetup,
  missingScenarioInput,
  previewHasDangerous,
  scenarioRequest,
  useOnboardingScenarios,
  type ScenarioPreviewState,
} from '@/app/wizard/components/scenarios';
import type { WizardScenarioAnswers } from '@/app/infra/entities/api';
import type {
  OnboardingScenario,
  OnboardingScenarioApplyResult,
  OnboardingScenarioPreview,
} from '@/app/infra/entities/onboarding';
import { queueAssistantRequest } from '@/app/home/components/assistant/assistant-bridge';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import {
  prepareWizardBot,
  wizardBindingsIfMissing,
  type WizardDraft,
} from '@/app/wizard/bot-setup';

type RunnerInstallProgress = { stage: InstallStage; percent: number };

type RunnerPluginStatus = 'installed' | 'debug';

type AIChoice = 'more-features' | 'external' | 'own-model';

import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import type { AsyncTask } from '@/app/infra/entities/api';
import {
  InstallStage,
  asyncTaskToPluginInstallTask,
} from '@/app/home/plugins/components/plugin-install-task/PluginInstallTaskContext';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { Input } from '@/components/ui/input';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { LoadingSpinner } from '@/components/ui/loading-spinner';
import { cn } from '@/lib/utils';
import { LanguageSelector } from '@/components/ui/language-selector';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

// Keep the old model-only path resumable without offering it to new users.
const CUSTOM_SCENARIO = 'custom';

/** Persisted IDs, independent of the order in which steps appear. */
const STEP = {
  scenario: 0,
  platform: 1,
  botConfig: 2,
  aiEngine: 3,
  setup: 4,
  done: 5,
} as const;
const EMPTY_ANSWERS: WizardScenarioAnswers = { answers: {} };
const WIZARD_RUNNER_INSTALL_SCOPE = 'wizard';

function adapterSupportsMessages(adapter: Adapter) {
  const events = adapter.spec.supported_events;
  return !events?.length || events.includes('message.received');
}

// ---------------------------------------------------------------------------
// Main Wizard Page (full-screen, no sidebar)
// ---------------------------------------------------------------------------

export default function WizardPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  // ---- Wizard state ----
  const [currentStep, setCurrentStep] = useState(0);
  const [modelChoice, setModelChoice] = useState<AIChoice>('more-features');
  const [ownModelSelection, setOwnModelSelection] =
    useState<OwnModelSelection | null>(null);
  const [preparingDefault, setPreparingDefault] = useState(false);
  const [defaultPreparationProgress, setDefaultPreparationProgress] =
    useState(0);
  const [selectedAdapter, setSelectedAdapter] = useState<string | null>(null);
  const [selectedRunner, setSelectedRunner] = useState<string | null>(null);
  const [botName, setBotName] = useState('');
  const [botDescription, _setBotDescription] = useState('');
  const [adapterConfig, setAdapterConfig] = useState<Record<string, unknown>>(
    {},
  );
  const [runnerConfig, setRunnerConfig] = useState<Record<string, unknown>>({});
  const [createdBotUuid, setCreatedBotUuid] = useState<string | null>(null);
  const botDraft = useRef<WizardDraft | null>(null);
  const botOperationPending = useRef(false);
  const [createdPipelineUuid, setCreatedPipelineUuid] = useState<string | null>(
    null,
  );
  const [webhookUrl, setWebhookUrl] = useState<string>('');
  const [extraWebhookUrl, setExtraWebhookUrl] = useState<string>('');

  // ---- Remote data ----
  const [adapters, setAdapters] = useState<Adapter[]>([]);
  const [aiConfigTab, setAiConfigTab] = useState<PipelineConfigTab | null>(
    null,
  );
  const [marketplaceRunners, setMarketplaceRunners] = useState<PluginV4[]>([]);
  const [installedPluginIds, setInstalledPluginIds] = useState<string[]>([]);
  const [runnerPluginStatuses, setRunnerPluginStatuses] = useState<
    Record<string, RunnerPluginStatus>
  >({});
  const [runnerPluginDescriptions, setRunnerPluginDescriptions] = useState<
    Record<string, I18nObject>
  >({});
  const [isRunnerCatalogLoading, setIsRunnerCatalogLoading] = useState(true);
  const [runnerCatalogError, setRunnerCatalogError] = useState(false);
  const [installingRunnerPluginId, setInstallingRunnerPluginId] = useState<
    string | null
  >(null);
  const [runnerInstallProgress, setRunnerInstallProgress] = useState<
    Record<string, RunnerInstallProgress>
  >({});
  const [runnerInstallError, setRunnerInstallError] = useState<string | null>(
    null,
  );
  const [isLoading, setIsLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [isCreatingBot, setIsCreatingBot] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isSavingBot, setIsSavingBot] = useState(false);
  const [botSaved, setBotSaved] = useState(false);
  const [pageBotPreviewRequest, setPageBotPreviewRequest] = useState(0);
  const [messageReceived, setMessageReceived] = useState(false);
  const [selectedScenario, setSelectedScenario] = useState<string | null>(null);
  const [scenarioAnswers, setScenarioAnswers] =
    useState<WizardScenarioAnswers>(EMPTY_ANSWERS);
  const [scenarioPreview, setScenarioPreview] = useState<ScenarioPreviewState>({
    status: 'incomplete',
  });
  const [dangerAcknowledged, setDangerAcknowledged] = useState(false);
  const [isApplyingScenario, setIsApplyingScenario] = useState(false);
  const [appliedScenario, setAppliedScenario] =
    useState<OnboardingScenarioApplyResult | null>(null);
  const {
    scenarios,
    error: scenariosError,
    retry: retryScenarios,
  } = useOnboardingScenarios(!isLoading && !loadFailed);
  const requestedScenario = searchParams.get('scenario');
  useEffect(() => {
    // Never replace an existing draft with the suggestion from a link.
    if (
      !requestedScenario ||
      selectedScenario ||
      !scenarios ||
      currentStep !== STEP.scenario
    )
      return;
    if (
      requestedScenario === EXTERNAL_SCENARIO ||
      requestedScenario === EXPLORE_SCENARIO ||
      scenarios.some(({ id }) => id === requestedScenario)
    ) {
      setSelectedScenario(requestedScenario);
    }
  }, [requestedScenario, scenarios, currentStep, selectedScenario]);
  const scenario: OnboardingScenario | null = useMemo(
    () => scenarios?.find((item) => item.id === selectedScenario) ?? null,
    [scenarios, selectedScenario],
  );
  const external = selectedScenario === EXTERNAL_SCENARIO;
  const exploring = selectedScenario === EXPLORE_SCENARIO;
  const aiChoice = external ? 'external' : modelChoice;
  const usesScenario =
    !external &&
    !exploring &&
    selectedScenario !== null &&
    selectedScenario !== CUSTOM_SCENARIO;
  const startStep = { step: STEP.scenario, label: t('wizard.step.scenario') };
  const botSteps = [
    { step: STEP.platform, label: t('wizard.step.platform') },
    { step: STEP.botConfig, label: t('wizard.step.botConfig') },
  ];
  const doneStep = { step: STEP.done, label: t('wizard.step.done') };
  const stepItems = exploring
    ? [startStep]
    : external
      ? [
          startStep,
          { step: STEP.aiEngine, label: t('wizard.scenario.externalTitle') },
          ...botSteps,
          doneStep,
        ]
      : [
          startStep,
          ...botSteps,
          { step: STEP.aiEngine, label: t('wizard.step.aiEngine') },
          ...(selectedScenario === CUSTOM_SCENARIO
            ? []
            : [{ step: STEP.setup, label: t('wizard.step.setup') }]),
          doneStep,
        ];
  const position = stepItems.findIndex(({ step }) => step === currentStep);

  const loadRunnerCatalog = useCallback(async () => {
    setIsRunnerCatalogLoading(true);
    setRunnerCatalogError(false);
    try {
      const catalog = await fetchRunnerCatalog('agent');
      setMarketplaceRunners(catalog.marketplaceRunners);
      setInstalledPluginIds(catalog.installedPluginIds);
    } catch (error) {
      console.error('Failed to load Runner catalog', error);
      setRunnerCatalogError(true);
    } finally {
      setIsRunnerCatalogLoading(false);
    }
  }, []);

  useEffect(() => {
    if (currentStep !== STEP.aiEngine || aiChoice !== 'external') return;
    void loadRunnerCatalog();
    let cancelled = false;
    // Local status remains available even when the marketplace cannot be reached.
    void backendClient
      .getPlugins()
      .then(({ plugins }) => {
        if (cancelled) return;
        setRunnerPluginDescriptions(
          Object.fromEntries(
            plugins.flatMap((plugin) => {
              const { author, name, description } =
                plugin.manifest.manifest.metadata;
              return description
                ? [[`${author ?? ''}/${name}`, description]]
                : [];
            }),
          ),
        );
        setRunnerPluginStatuses(
          Object.fromEntries(
            plugins.map((plugin) => {
              const { author, name } = plugin.manifest.manifest.metadata;
              return [
                `${author ?? ''}/${name}`,
                plugin.debug ? 'debug' : 'installed',
              ];
            }),
          ),
        );
      })
      .catch((error) =>
        console.error('Failed to load local Runner status', error),
      );
    return () => {
      cancelled = true;
    };
  }, [loadRunnerCatalog, currentStep, aiChoice]);

  // Keep only the latest answers while a save is in flight. Completing or
  // skipping must clear progress after, not before, that final write.
  const lastSave = useRef(Promise.resolve());
  const latestDraft = useRef<WizardProgress | null>(null);
  const endWizard = useCallback(async (status: 'skipped' | 'completed') => {
    await lastSave.current;
    await leaveWizard(status);
  }, []);
  const saveProgress = useCallback(
    (overrides: Partial<WizardProgress> = {}) => {
      const progress: WizardProgress = {
        step: overrides.step ?? currentStep,
        flow: 'scenarios',
        selected_scenario:
          overrides.selected_scenario !== undefined
            ? overrides.selected_scenario
            : selectedScenario,
        scenario_answers:
          overrides.scenario_answers !== undefined
            ? overrides.scenario_answers
            : scenarioAnswers,
        selected_adapter:
          overrides.selected_adapter !== undefined
            ? overrides.selected_adapter
            : selectedAdapter,
        created_bot_uuid:
          overrides.created_bot_uuid !== undefined
            ? overrides.created_bot_uuid
            : createdBotUuid,
        created_pipeline_uuid:
          overrides.created_pipeline_uuid !== undefined
            ? overrides.created_pipeline_uuid
            : createdPipelineUuid,
        bot_saved: overrides.bot_saved ?? botSaved,
        message_received: overrides.message_received ?? messageReceived,
        selected_runner:
          overrides.selected_runner !== undefined
            ? overrides.selected_runner
            : selectedRunner,
      };
      const workspace = getActiveWorkspaceUuid();
      latestDraft.current = progress;
      lastSave.current = lastSave.current.then(async () => {
        if (
          progress !== latestDraft.current ||
          workspace !== getActiveWorkspaceUuid()
        )
          return;
        try {
          await backendClient.saveWizardProgress(progress);
          systemInfo.wizard_progress = progress;
        } catch (err) {
          console.error('Failed to save wizard progress', err);
        }
      });
    },
    [
      currentStep,
      selectedScenario,
      scenarioAnswers,
      selectedAdapter,
      createdBotUuid,
      createdPipelineUuid,
      botSaved,
      messageReceived,
      selectedRunner,
    ],
  );

  // ---- Fetch remote data & restore progress ----
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        // Resolve the Account's Workspace before loading scoped wizard data.
        const workspaceResult = await bootstrapWorkspaceSession();
        if (cancelled) return;
        if (workspaceResult.status === 'selection-required') {
          const returnTo = requestedScenario
            ? `/wizard?scenario=${encodeURIComponent(requestedScenario)}`
            : '/wizard';
          navigate(
            `/workspaces/select?returnTo=${encodeURIComponent(returnTo)}`,
            { replace: true },
          );
          return;
        }
        if (workspaceResult.status === 'unavailable') {
          throw new Error('No Workspace is available for this Account');
        }
        if (!canStartWizard(workspaceResult.workspace)) {
          navigate('/home/bots', { replace: true });
          return;
        }
        await initializeSystemInfo({ throwOnError: true });

        const [adaptersResp, metadataResp] = await Promise.all([
          backendClient.getAdapters(),
          backendClient.getGeneralPipelineMetadata(),
        ]);
        if (cancelled) return;
        setAdapters(adaptersResp.adapters);
        const aiTab = metadataResp.configs.find((c) => c.name === 'ai');
        if (aiTab) setAiConfigTab(aiTab);

        // Restore wizard progress if available
        const progress = systemInfo.wizard_progress;
        // Drafts without a flow come from the platform-first wizard: no
        // scenario step, and every later step sat one index lower.
        const scenarioFlow = progress?.flow === 'scenarios';
        const externalDraft =
          scenarioFlow && progress?.selected_scenario === EXTERNAL_SCENARIO;
        // Credentials belong to the pipeline, never to the wizard progress.
        const draftRunner =
          externalDraft &&
          aiTab?.stages.find(
            (stage) =>
              stage.name === progress?.selected_runner &&
              stage.name !== LOCAL_AGENT_RUNNER_ID,
          );
        if (draftRunner) {
          setSelectedRunner(draftRunner.name);
          setRunnerConfig(
            withNewChatRunnerDefaults(
              getDefaultValues(draftRunner.config),
              draftRunner.config,
            ),
          );
        }
        if (progress && scenarioFlow && !progress.created_bot_uuid) {
          if (progress.selected_scenario) {
            setSelectedScenario(progress.selected_scenario);
            setScenarioAnswers(progress.scenario_answers ?? EMPTY_ANSWERS);
            setCurrentStep(
              externalDraft && progress.step !== STEP.scenario
                ? STEP.aiEngine
                : Math.min(progress.step, STEP.platform),
            );
          }
        }
        if (progress && progress.created_bot_uuid) {
          // Verify the bot still exists before restoring
          try {
            // Drafts of the retired Agent-based scenarios may point at
            // Agents. Leave those resources untouched and start over.
            if (
              !scenarioFlow &&
              progress.selected_scenario &&
              progress.selected_scenario !== 'message_reply'
            ) {
              throw new Error(
                'Scenario-based wizard draft is no longer supported',
              );
            }
            // Old drafts have no Setup step: their last step (3) is Done.
            const restoredStep = scenarioFlow
              ? progress.step
              : progress.step >= 3
                ? STEP.done
                : progress.step + 1;
            setSelectedScenario(
              scenarioFlow
                ? (progress.selected_scenario ?? CUSTOM_SCENARIO)
                : CUSTOM_SCENARIO,
            );
            if (scenarioFlow && progress.scenario_answers)
              setScenarioAnswers(progress.scenario_answers);
            const botData = await backendClient.getBot(
              progress.created_bot_uuid,
            );
            if (cancelled) return;

            const savedAdapter =
              progress.selected_adapter ?? botData.bot.adapter;
            const restoredAdapter =
              savedAdapter === 'http-bot-omni' ? 'http_bot' : savedAdapter;
            const restoredConfig = (botData.bot.adapter_config ?? {}) as Record<
              string,
              unknown
            >;
            const configToRestore = ensureHttpBotSigningSecret(
              restoredAdapter,
              restoredConfig,
            );
            const configNeedsSave = configToRestore !== restoredConfig;

            setSelectedAdapter(restoredAdapter);
            setCreatedBotUuid(progress.created_bot_uuid);
            const restoredPipelineUuid =
              progress.created_pipeline_uuid ??
              botData.bot.event_bindings?.find(
                (binding) =>
                  binding.event_pattern === 'message.received' &&
                  binding.target_type === 'pipeline',
              )?.target_uuid ??
              null;
            setCreatedPipelineUuid(restoredPipelineUuid);
            let pipelineReady = false;
            if (restoredPipelineUuid) {
              const { pipeline } =
                await backendClient.getPipeline(restoredPipelineUuid);
              const config = pipeline.config as unknown as Record<
                string,
                unknown
              >;
              const ai = config.ai as
                | {
                    runner?: { id?: string };
                    runner_config?: Record<
                      string,
                      { model?: { primary?: string } }
                    >;
                  }
                | undefined;
              const id = ai?.runner?.id;
              pipelineReady =
                !!id &&
                !!aiTab?.stages.some((stage) => stage.name === id) &&
                (id !== LOCAL_AGENT_RUNNER_ID ||
                  !!ai?.runner_config?.[id]?.model?.primary);
              if (externalDraft) {
                pipelineReady =
                  !!draftRunner && draftRunner.name === id && pipelineReady;
                if (pipelineReady && id && !cancelled)
                  setRunnerConfig(ai?.runner_config?.[id] ?? {});
              }
            }
            if (cancelled) return;
            setBotSaved(
              !configNeedsSave &&
                pipelineReady &&
                (progress.bot_saved ?? false),
            );
            setMessageReceived(progress.message_received ?? false);
            if (!externalDraft) setSelectedRunner(progress.selected_runner);

            // Restore bot name from fetched bot data
            setBotName(botData.bot.name);
            setAdapterConfig(configToRestore);

            // Restore webhook URLs
            const runtimeValues = botData.bot.adapter_runtime_values as
              Record<string, unknown> | undefined;
            setWebhookUrl((runtimeValues?.webhook_full_url as string) || '');
            setExtraWebhookUrl(
              (runtimeValues?.extra_webhook_full_url as string) || '',
            );

            // Later steps are resumable so a refresh cannot create a duplicate processor.
            setCurrentStep(
              restoredStep === STEP.scenario
                ? STEP.scenario
                : pipelineReady
                  ? Math.min(restoredStep, STEP.done)
                  : externalDraft
                    ? STEP.aiEngine
                    : STEP.botConfig,
            );
          } catch {
            // Clear stale or unsupported progress without modifying its resources.
            if (cancelled) return;
            await backendClient
              .saveWizardProgress({
                step: 0,
                flow: 'scenarios',
                selected_scenario: null,
                scenario_answers: null,
                selected_adapter: null,
                created_bot_uuid: null,
                created_pipeline_uuid: null,
                bot_saved: false,
                message_received: false,
                selected_runner: null,
              })
              .catch(() => {});
          }
        }
      } catch (err) {
        console.error('Failed to load wizard data', err);
        if (!cancelled) setLoadFailed(true);
      }
      if (!cancelled) setIsLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, [navigate, requestedScenario]);

  // ---- Derived data ----

  const runnerStage: PipelineConfigStage | undefined = useMemo(
    () => aiConfigTab?.stages.find((s) => s.name === 'runner'),
    [aiConfigTab],
  );

  const runnerOptions = useMemo(() => {
    if (!runnerStage) return [];
    const runnerField = runnerStage.config.find((c) => c.name === 'id');
    return runnerField?.options ?? [];
  }, [runnerStage]);

  const selectedRunnerConfigStage: PipelineConfigStage | undefined =
    useMemo(() => {
      if (!selectedRunner || !aiConfigTab) return undefined;
      return aiConfigTab.stages.find((s) => s.name === selectedRunner);
    }, [selectedRunner, aiConfigTab]);

  // Adapter spec config for the selected adapter
  const selectedAdapterConfig: IDynamicFormItemSchema[] = useMemo(() => {
    const adapter = adapters.find((a) => a.name === selectedAdapter);
    if (!adapter) return [];
    return adapter.spec.config.map(
      (item) =>
        new DynamicFormItemConfig({
          default: item.default,
          id: UUID.generate(),
          label: item.label,
          description: item.description,
          name: item.name,
          required: item.required,
          type: parseDynamicFormItemType(item.type),
          options: item.options,
          show_if: item.show_if,
          login_platform: item.login_platform,
          url: item.url,
          download_filename: item.download_filename,
          help_links: item.help_links,
          help_label: item.help_label,
        }),
    );
  }, [adapters, selectedAdapter]);

  // Runner config items
  const selectedRunnerConfigItems: IDynamicFormItemSchema[] = useMemo(() => {
    if (!selectedRunnerConfigStage) return [];
    return selectedRunnerConfigStage.config.map(
      (item) =>
        new DynamicFormItemConfig({
          default: item.default,
          id: UUID.generate(),
          label: item.label,
          description: item.description,
          name: item.name,
          required: item.required,
          type: parseDynamicFormItemType(item.type),
          options: item.options,
          show_if: item.show_if,
          login_platform: item.login_platform,
          url: item.url,
          download_filename: item.download_filename,
          help_links: item.help_links,
          help_label: item.help_label,
        }),
    );
  }, [selectedRunnerConfigStage]);

  const isRunnerConfigComplete = useMemo(
    () =>
      isRequiredRunnerConfigComplete(selectedRunnerConfigItems, runnerConfig),
    [selectedRunnerConfigItems, runnerConfig],
  );

  // ---- Runner selection with progress saving ----
  const handleSelectRunner = useCallback(
    (
      runner: string | null,
      configTab: PipelineConfigTab | null = aiConfigTab,
    ) => {
      setSelectedRunner(runner);
      const configStage = configTab?.stages.find((s) => s.name === runner);
      const defaults = configStage
        ? withNewChatRunnerDefaults(
            getDefaultValues(configStage.config),
            configStage.config,
          )
        : {};
      setRunnerConfig(defaults);
      saveProgress({ step: STEP.aiEngine, selected_runner: runner });
    },
    [aiConfigTab, saveProgress],
  );

  const updateRunnerInstallProgress = useCallback(
    (pluginId: string, task: AsyncTask) => {
      const progress = asyncTaskToPluginInstallTask(task);
      const registering = task.runtime.done && !task.runtime.exception;
      setRunnerInstallProgress((current) => ({
        ...current,
        [pluginId]: {
          stage: registering ? InstallStage.LAUNCHING : progress.stage,
          percent: registering ? 95 : progress.overallProgress,
        },
      }));
    },
    [],
  );

  const finishRunnerProgress = useCallback(
    (pluginId: string, failed = false) => {
      setRunnerInstallProgress((current) => ({
        ...current,
        [pluginId]: {
          stage: failed ? InstallStage.ERROR : InstallStage.DONE,
          percent: failed ? (current[pluginId]?.percent ?? 0) : 100,
        },
      }));
    },
    [],
  );

  const handleInstallRunner = useCallback(
    async (plugin: PluginV4) => {
      const pluginId = marketplacePluginId(plugin);
      setInstallingRunnerPluginId(pluginId);
      setRunnerInstallError(null);
      setRunnerInstallProgress((current) => ({
        ...current,
        [pluginId]: { stage: InstallStage.CHECKING, percent: 0 },
      }));

      try {
        const installed = await installMarketplaceRunner(plugin, {
          scope: WIZARD_RUNNER_INSTALL_SCOPE,
          autoConfirmPermissions: true,
          onProgress: (task) => updateRunnerInstallProgress(pluginId, task),
        });
        finishRunnerProgress(pluginId);
        setAiConfigTab(installed.configTab);
        setRunnerPluginStatuses((current) => ({
          ...current,
          [pluginId]: 'installed',
        }));
        setInstalledPluginIds((current) =>
          current.includes(pluginId) ? current : [...current, pluginId],
        );
        handleSelectRunner(installed.runner.name, installed.configTab);
        toast.success(
          t('wizard.aiEngine.installSuccess', {
            runner: extractI18nObject(plugin.label),
          }),
        );
      } catch (error) {
        finishRunnerProgress(pluginId, true);
        let message = getErrorMessage(error);
        if (error instanceof RunnerMarketplaceError) {
          const key =
            error.code === 'version-unavailable'
              ? 'wizard.aiEngine.versionUnavailable'
              : error.code === 'install-timeout'
                ? 'wizard.aiEngine.installTimeout'
                : 'wizard.aiEngine.registrationTimeout';
          message = t(key);
        }
        message ||= t('wizard.aiEngine.installFailed');
        setRunnerInstallError(message);
        toast.error(message);
      } finally {
        setInstallingRunnerPluginId(null);
      }
    },
    [handleSelectRunner, updateRunnerInstallProgress, finishRunnerProgress, t],
  );

  useEffect(() => {
    if (isLoading || currentStep !== STEP.aiEngine || aiChoice !== 'external')
      return;
    const pending = readPendingRunnerInstall(WIZARD_RUNNER_INSTALL_SCOPE);
    if (!pending) return;

    let cancelled = false;
    setInstallingRunnerPluginId(pending.pluginId);
    setRunnerInstallError(null);
    void resumePendingRunnerInstall(WIZARD_RUNNER_INSTALL_SCOPE, (task) => {
      if (!cancelled) updateRunnerInstallProgress(pending.pluginId, task);
    })
      .then((installed) => {
        if (cancelled || !installed) return;
        finishRunnerProgress(pending.pluginId);
        setAiConfigTab(installed.configTab);
        setRunnerPluginStatuses((current) => ({
          ...current,
          [pending.pluginId]: 'installed',
        }));
        setInstalledPluginIds((current) =>
          current.includes(pending.pluginId)
            ? current
            : [...current, pending.pluginId],
        );
        handleSelectRunner(installed.runner.name, installed.configTab);
        toast.success(
          t('wizard.aiEngine.installSuccess', {
            runner: pending.pluginLabel,
          }),
        );
      })
      .catch((error) => {
        if (cancelled) return;
        finishRunnerProgress(pending.pluginId, true);
        const message =
          getErrorMessage(error) || t('wizard.aiEngine.installFailed');
        setRunnerInstallError(message);
        toast.error(message);
      })
      .finally(() => {
        if (!cancelled) setInstallingRunnerPluginId(null);
      });

    return () => {
      cancelled = true;
    };
  }, [
    handleSelectRunner,
    currentStep,
    aiChoice,
    isLoading,
    updateRunnerInstallProgress,
    finishRunnerProgress,
    t,
  ]);

  // ---- Navigation helpers ----

  const canProceed = useCallback((): boolean => {
    switch (currentStep) {
      case STEP.scenario:
        return (
          selectedScenario === EXTERNAL_SCENARIO ||
          selectedScenario === EXPLORE_SCENARIO ||
          scenario !== null
        );
      case STEP.platform:
        return selectedAdapter !== null;
      case STEP.botConfig:
        return createdBotUuid !== null && botSaved && messageReceived;
      case STEP.aiEngine:
        if (aiChoice === 'own-model') return ownModelSelection !== null;
        if (aiChoice === 'external')
          return (
            selectedRunner !== null &&
            isRunnerConfigComplete &&
            !installingRunnerPluginId
          );
        return createdPipelineUuid !== null;
      case STEP.setup:
        return (
          scenario !== null &&
          !missingScenarioInput(scenario, scenarioAnswers) &&
          scenarioPreview.status === 'ready' &&
          (!previewHasDangerous(scenarioPreview.preview) || dangerAcknowledged)
        );
      default:
        return false;
    }
  }, [
    currentStep,
    selectedScenario,
    scenario,
    scenarioAnswers,
    scenarioPreview,
    dangerAcknowledged,
    aiChoice,
    ownModelSelection,
    createdPipelineUuid,
    selectedAdapter,
    createdBotUuid,
    botSaved,
    messageReceived,
    selectedRunner,
    isRunnerConfigComplete,
    installingRunnerPluginId,
  ]);

  function goNext() {
    const next = stepItems[position + 1];
    if (!next || !canProceed()) return;
    // Revisit the enable step after editing the external connection.
    const reconfigure = external && currentStep === STEP.aiEngine;
    if (reconfigure) setBotSaved(false);
    setCurrentStep(next.step);
    saveProgress({ step: next.step, ...(reconfigure && { bot_saved: false }) });
  }

  function goPrev() {
    const prev = stepItems[position - 1];
    if (!prev) return;
    setCurrentStep(prev.step);
    saveProgress({ step: prev.step });
  }

  // ---- Create Bot ----
  // Creates a disabled bot using the adapter label as name.

  const handleCreateBot = useCallback(async () => {
    if (!selectedAdapter || botOperationPending.current) return;
    botOperationPending.current = true;
    setIsCreatingBot(true);

    try {
      if (createdBotUuid) {
        const existing = (await backendClient.getBot(createdBotUuid)).bot;
        if (existing.adapter === selectedAdapter) {
          // Returning to the platform step must retain unsaved form values too.
          setCurrentStep(STEP.botConfig);
          saveProgress({ step: STEP.botConfig });
          return;
        }
      }
      // Use adapter label as default bot name
      const adapter = adapters.find((a) => a.name === selectedAdapter);
      const defaultName = adapter
        ? extractI18nObject(adapter.label)
        : selectedAdapter;
      setBotName(defaultName);

      const defaultConfig = adapter
        ? getDefaultValues(adapter.spec.config)
        : {};
      const initialConfig = ensureHttpBotSigningSecret(
        selectedAdapter,
        defaultConfig,
      );
      setAdapterConfig(initialConfig);

      const bot: Bot = {
        name: defaultName,
        description: '',
        adapter: selectedAdapter,
        adapter_config: initialConfig,
        enable: false,
      };
      if (!botDraft.current || botDraft.current.adapter !== selectedAdapter) {
        botDraft.current = {
          adapter: selectedAdapter,
          botUuid: null,
          pipelineUuid: null,
        };
      }
      const resp = await prepareWizardBot(
        backendClient,
        botDraft.current,
        bot,
        `${defaultName} ${t('agents.pipelineType')}`,
        {
          person: t('bots.routeNote.templatePerson'),
          group: t('bots.routeNote.templateGroup'),
        },
      );
      setBotName(resp.bot.name);
      setAdapterConfig(
        (resp.bot.adapter_config ?? initialConfig) as Record<string, unknown>,
      );
      setBotSaved(false);
      setMessageReceived(false);
      setCreatedBotUuid(resp.uuid);
      setCreatedPipelineUuid(botDraft.current.pipelineUuid);

      // Fetch runtime info to get webhook URL(s)
      try {
        const botData = await backendClient.getBot(resp.uuid);
        const runtimeValues = botData.bot.adapter_runtime_values as
          Record<string, unknown> | undefined;
        setWebhookUrl((runtimeValues?.webhook_full_url as string) || '');
        setExtraWebhookUrl(
          (runtimeValues?.extra_webhook_full_url as string) || '',
        );
      } catch {
        // Non-critical — webhook URL display is optional
      }

      // Advance to the bot step
      setCurrentStep(STEP.botConfig);

      // Persist progress
      saveProgress({
        step: STEP.botConfig,
        selected_adapter: selectedAdapter,
        created_bot_uuid: resp.uuid,
        created_pipeline_uuid: botDraft.current.pipelineUuid,
        bot_saved: false,
        message_received: false,
        selected_runner: external ? selectedRunner : null,
      });
    } catch (err) {
      const apiErr = err as { msg?: string };
      toast.error(
        t('wizard.createError') + (apiErr?.msg ? `: ${apiErr.msg}` : ''),
      );
    } finally {
      botOperationPending.current = false;
      setIsCreatingBot(false);
    }
  }, [
    selectedAdapter,
    adapters,
    createdBotUuid,
    external,
    selectedRunner,
    t,
    saveProgress,
  ]);

  // ---- Save Bot Config & Enable ----
  // Updates the bot's adapter config and enables it.

  const handleSaveBot = useCallback(async () => {
    if (!createdBotUuid || !selectedAdapter || botOperationPending.current)
      return;
    if (external && (!selectedRunner || !isRunnerConfigComplete)) {
      setCurrentStep(STEP.aiEngine);
      return;
    }
    botOperationPending.current = true;
    setIsSavingBot(true);
    setBotSaved(false);
    let previewPipelineUuid = createdPipelineUuid;
    let createdPreviewPipelineUuid: string | null = null;

    try {
      const configToSave = ensureHttpBotSigningSecret(
        selectedAdapter,
        adapterConfig,
      );
      setAdapterConfig(configToSave);

      if (!previewPipelineUuid) {
        const pipelineResp = await backendClient.createPipeline({
          name: `${botName} ${t('agents.pipelineType')}`,
          description: botDescription || '',
          config: {},
        });
        previewPipelineUuid = pipelineResp.uuid;
        createdPreviewPipelineUuid = pipelineResp.uuid;
      }

      const { pipeline } = await backendClient.getPipeline(previewPipelineUuid);
      const config = pipeline.config as unknown as Record<string, unknown>;
      if (external && selectedRunner) {
        await backendClient.updatePipeline(previewPipelineUuid, {
          config: configureExternalRunner(config, selectedRunner, runnerConfig),
        });
      } else {
        setDefaultPreparationProgress(0);
        setPreparingDefault(true);
        const onDefaultInstallProgress = (task: AsyncTask) => {
          const progress = asyncTaskToPluginInstallTask(task);
          // Reserve the final 10% for registration, model setup and bot binding.
          setDefaultPreparationProgress(
            Math.min(90, Math.round(progress.overallProgress * 0.9)),
          );
        };
        const metadata = await backendClient.getGeneralPipelineMetadata();
        let configTab = metadata.configs.find((tab) => tab.name === 'ai');
        if (
          !configTab?.stages.some(
            (stage) => stage.name === LOCAL_AGENT_RUNNER_ID,
          )
        ) {
          const scope = 'wizard-default';
          const pending = readPendingRunnerInstall(scope);
          const installed = pending
            ? await resumePendingRunnerInstall(scope, onDefaultInstallProgress)
            : await installMarketplaceRunner(
                (
                  await (
                    await getCloudServiceClient()
                  ).getPluginDetail('langbot-team', 'LocalAgent')
                ).plugin,
                {
                  scope,
                  autoConfirmPermissions: true,
                  onProgress: onDefaultInstallProgress,
                },
              );
          configTab = installed?.configTab;
        }
        const localStage = configTab?.stages.find(
          (stage) => stage.name === LOCAL_AGENT_RUNNER_ID,
        );
        if (!localStage)
          throw new Error(t('wizard.aiEngine.defaultRunnerUnavailable'));
        setAiConfigTab(configTab ?? null);
        setDefaultPreparationProgress(92);

        const ai = (config.ai ?? {}) as Record<string, unknown>;
        const configs = (ai.runner_config ?? {}) as Record<
          string,
          Record<string, unknown>
        >;
        const localConfig = {
          ...withNewChatRunnerDefaults(
            getDefaultValues(localStage.config),
            localStage.config,
          ),
          ...configs[LOCAL_AGENT_RUNNER_ID],
        };
        const model = localConfig.model as { primary?: string } | undefined;
        const modelUuid =
          model?.primary ||
          (await backendClient.getWizardRecommendedModel()).uuid;
        if (!modelUuid)
          throw new Error(t('wizard.aiEngine.defaultModelUnavailable'));
        setDefaultPreparationProgress(96);
        await backendClient.updatePipeline(previewPipelineUuid, {
          config: configureLocalAgentPrimaryModel(
            {
              ...config,
              ai: {
                ...ai,
                runner_config: {
                  ...configs,
                  [LOCAL_AGENT_RUNNER_ID]: localConfig,
                },
              },
            },
            modelUuid,
          ),
        });
        setDefaultPreparationProgress(98);
      }

      const botUpdate: Partial<Bot> = {
        name: botName,
        description: botDescription || '',
        adapter: selectedAdapter,
        adapter_config: configToSave,
        enable: true,
      };
      const currentBot = (await backendClient.getBot(createdBotUuid)).bot;
      Object.assign(
        botUpdate,
        wizardBindingsIfMissing(currentBot, previewPipelineUuid, {
          person: t('bots.routeNote.templatePerson'),
          group: t('bots.routeNote.templateGroup'),
        }),
      );

      await backendClient.updateBot(createdBotUuid, botUpdate);
      setDefaultPreparationProgress(100);
      if (previewPipelineUuid !== createdPipelineUuid) {
        setCreatedPipelineUuid(previewPipelineUuid);
      }
      setBotSaved(true);
      if (selectedAdapter === 'web_page_bot') {
        setPageBotPreviewRequest((request) => request + 1);
      }
      setMessageReceived(false);

      // Re-fetch runtime info to get updated webhook URL(s)
      try {
        const botData = await backendClient.getBot(createdBotUuid);
        const runtimeValues = botData.bot.adapter_runtime_values as
          Record<string, unknown> | undefined;
        setWebhookUrl((runtimeValues?.webhook_full_url as string) || '');
        setExtraWebhookUrl(
          (runtimeValues?.extra_webhook_full_url as string) || '',
        );
      } catch {
        // Non-critical
      }

      // Persist progress
      saveProgress({
        step: STEP.botConfig,
        created_pipeline_uuid: previewPipelineUuid,
        bot_saved: true,
        message_received: false,
      });
    } catch (err) {
      if (createdPreviewPipelineUuid) {
        try {
          await backendClient.deletePipeline(createdPreviewPipelineUuid);
        } catch (rollbackError) {
          console.warn(
            'Failed to roll back wizard preview pipeline',
            rollbackError,
          );
        }
      }
      toast.error(`${t('wizard.createError')}: ${getErrorMessage(err)}`);
    } finally {
      botOperationPending.current = false;
      setPreparingDefault(false);
      setIsSavingBot(false);
    }
  }, [
    createdBotUuid,
    selectedAdapter,
    botName,
    botDescription,
    adapterConfig,
    createdPipelineUuid,
    external,
    selectedRunner,
    runnerConfig,
    isRunnerConfigComplete,
    t,
    saveProgress,
  ]);

  const handleMessageReceived = useCallback(() => {
    if (messageReceived) return;
    setMessageReceived(true);
    saveProgress({ step: STEP.botConfig, message_received: true });
  }, [messageReceived, saveProgress]);

  // ---- Apply a model choice to the connected pipeline ----

  const handleFinish = useCallback(async () => {
    if (!createdBotUuid || !createdPipelineUuid || !canProceed()) return;
    setIsSubmitting(true);
    let createdModelUuid: string | null = null;
    let modelBound = false;
    try {
      // The preview pipeline is already connected. Keeping the default requires no changes.
      if (aiChoice !== 'more-features') {
        const { pipeline } =
          await backendClient.getPipeline(createdPipelineUuid);
        const config = pipeline.config as unknown as Record<string, unknown>;
        let updatedConfig: Record<string, unknown>;
        if (aiChoice === 'own-model' && ownModelSelection) {
          const model = await backendClient.createProviderLLMModel({
            name: ownModelSelection.model.name,
            provider_uuid: ownModelSelection.providerUuid,
            abilities: ownModelSelection.model.abilities ?? [],
            reasoning_config: { level: 'provider_default' },
            context_length: ownModelSelection.model.context_length ?? null,
            extra_args: {},
          });
          createdModelUuid = model.uuid;
          updatedConfig = configureLocalAgentPrimaryModel(config, model.uuid);
        } else if (aiChoice === 'external' && selectedRunner) {
          updatedConfig = configureExternalRunner(
            config,
            selectedRunner,
            runnerConfig,
          );
        } else {
          return;
        }
        await backendClient.updatePipeline(createdPipelineUuid, {
          config: updatedConfig,
        });
        modelBound = true;
      }
      const nextStep = usesScenario ? STEP.setup : STEP.done;
      setCurrentStep(nextStep);
      saveProgress({
        step: nextStep,
        created_pipeline_uuid: createdPipelineUuid,
      });
    } catch (err) {
      if (createdModelUuid && !modelBound) {
        try {
          await backendClient.deleteProviderLLMModel(createdModelUuid);
        } catch (rollbackError) {
          console.warn('Failed to roll back wizard model', rollbackError);
        }
      }
      toast.error(`${t('wizard.createError')}: ${getErrorMessage(err)}`);
    } finally {
      setIsSubmitting(false);
    }
  }, [
    createdBotUuid,
    createdPipelineUuid,
    canProceed,
    aiChoice,
    ownModelSelection,
    selectedRunner,
    runnerConfig,
    usesScenario,
    saveProgress,
    t,
  ]);

  // ---- Scenario selection and application ----

  const handleSelectScenario = useCallback(
    (id: string) => {
      if (id === selectedScenario) return;
      setSelectedScenario(id);
      setScenarioAnswers(EMPTY_ANSWERS);
      setScenarioPreview({ status: 'incomplete' });
      setDangerAcknowledged(false);
      setAppliedScenario(null);
      const switchEngine = external !== (id === EXTERNAL_SCENARIO);
      if (switchEngine) setBotSaved(false);
      setModelChoice('more-features');
      setSelectedRunner(null);
      setRunnerConfig({});
      saveProgress({
        selected_scenario: id,
        scenario_answers: EMPTY_ANSWERS,
        selected_runner: null,
        ...(switchEngine && { bot_saved: false }),
      });
    },
    [selectedScenario, external, saveProgress],
  );

  const handleScenarioAnswersChange = useCallback(
    (value: WizardScenarioAnswers) => {
      setScenarioAnswers(value);
      setDangerAcknowledged(false);
      saveProgress({ scenario_answers: value });
    },
    [saveProgress],
  );

  const handleApplyScenario = useCallback(async () => {
    if (!scenario || !createdBotUuid || !createdPipelineUuid || !canProceed())
      return;
    setIsApplyingScenario(true);
    try {
      const result = await backendClient.applyOnboardingScenario(
        scenario.id,
        scenarioRequest(
          scenario,
          scenarioAnswers,
          createdBotUuid,
          createdPipelineUuid,
        ),
      );
      // A personal agent may get a dedicated copy; later steps must use it.
      setCreatedPipelineUuid(result.pipeline_uuid);
      setAppliedScenario(result);
      const answers = { ...scenarioAnswers, applied: true };
      setScenarioAnswers(answers);
      setCurrentStep(STEP.done);
      saveProgress({
        step: STEP.done,
        created_pipeline_uuid: result.pipeline_uuid,
        scenario_answers: answers,
      });
    } catch (err) {
      toast.error(
        `${t('wizard.scenario.applyError')}: ${getErrorMessage(err)}`,
      );
    } finally {
      setIsApplyingScenario(false);
    }
  }, [
    scenario,
    createdBotUuid,
    createdPipelineUuid,
    canProceed,
    scenarioAnswers,
    saveProgress,
    t,
  ]);

  // ---- Skip handler ----
  const [showSkipConfirm, setShowSkipConfirm] = useState(false);
  const [isSkipping, setIsSkipping] = useState(false);

  const handleSkipConfirm = useCallback(async () => {
    setIsSkipping(true);
    try {
      await endWizard('skipped');
    } catch {
      toast.error(t('wizard.skipSaveError'));
      setIsSkipping(false);
      return;
    }
    setIsSkipping(false);
    setShowSkipConfirm(false);
    navigate('/home', { replace: true });
  }, [navigate, endWizard, t]);

  // ---- Render ----

  if (isLoading || loadFailed) {
    return (
      <div
        style={{ top: 'var(--cloud-banner-height, 0px)' }}
        className="fixed inset-x-0 bottom-0 z-50 bg-(--lb-page) flex items-center justify-center"
      >
        {loadFailed ? (
          <div className="flex flex-col items-center gap-4 text-center">
            <p role="alert">{t('wizard.loadError')}</p>
            <Button onClick={() => window.location.reload()}>
              {t('common.retry')}
            </Button>
          </div>
        ) : (
          <LoadingSpinner text={t('wizard.loading')} />
        )}
      </div>
    );
  }

  const platform = adapters.find((item) => item.name === selectedAdapter);
  const platformDocs = getAdapterDocUrl(
    platform?.spec.help_links,
    i18n.language,
  );

  return (
    <div
      style={{ top: 'var(--cloud-banner-height, 0px)' }}
      className="fixed inset-x-0 bottom-0 z-50 flex flex-col bg-(--lb-page)"
    >
      <header className="grid shrink-0 grid-cols-[1fr_auto_1fr] items-center gap-2 px-4 py-3 sm:px-8 sm:py-4 lg:px-12 lg:py-[18px]">
        <div className="flex min-w-0 items-center gap-4">
          <BrandMark className="w-[92px] min-w-0 shrink sm:w-[110px]" />
          <span className="hidden truncate pl-4 text-sm text-muted-foreground lg:block">
            {t('sidebar.quickStart')}
          </span>
        </div>
        <div
          role="status"
          aria-label={t('sidebar.quickStart')}
          className="flex items-center gap-3 text-sm text-muted-foreground"
        >
          <span className="max-md:sr-only">{stepItems[position]?.label}</span>
          <span aria-hidden className="flex gap-1 overflow-hidden rounded-full">
            {stepItems.map(({ step, label }, index) => (
              <span
                key={step}
                title={label}
                className={cn(
                  'h-[5px] w-[clamp(6px,3vw,22px)] transition-colors',
                  index <= position
                    ? 'bg-(--lb-active-border)'
                    : 'bg-muted-foreground/15',
                )}
              />
            ))}
          </span>
          <span className="whitespace-nowrap tabular-nums max-md:sr-only">
            {position + 1} / {stepItems.length}
          </span>
        </div>
        <div className="flex min-w-0 items-center justify-self-end gap-1 sm:gap-3">
          <LanguageSelector triggerClassName="gap-1 border-0 bg-transparent px-1.5 text-muted-foreground shadow-none [&>svg]:mr-0 max-md:[&>svg:last-child]:hidden max-md:[&>span]:sr-only" />
          {currentStep < STEP.done && (
            <Button
              variant="ghost"
              size="sm"
              className="h-auto min-w-0 shrink px-1.5 whitespace-normal text-muted-foreground"
              onClick={() => setShowSkipConfirm(true)}
              disabled={
                isSkipping ||
                isSubmitting ||
                isCreatingBot ||
                isSavingBot ||
                isApplyingScenario ||
                !!installingRunnerPluginId
              }
            >
              {t('wizard.skip')}
              <ArrowRight className="max-sm:hidden" />
            </Button>
          )}
        </div>
      </header>

      {/* Step content */}
      <div
        key={currentStep}
        className={cn(
          'flex-1 min-h-0 px-4 sm:px-6 pb-4 sm:pb-6',
          currentStep === STEP.scenario
            ? 'pt-[clamp(16px,3dvh,24px)] sm:pt-[clamp(20px,5dvh,42px)]'
            : 'pt-5 sm:pt-8',
          currentStep === STEP.aiEngine &&
            aiChoice === 'external' &&
            selectedRunner
            ? 'lg:flex lg:flex-col lg:overflow-hidden overflow-y-auto'
            : 'overflow-y-auto',
        )}
      >
        {currentStep === STEP.scenario && (
          <StepScenario
            scenarios={scenarios}
            loadError={scenariosError}
            onRetry={retryScenarios}
            selected={selectedScenario}
            onSelect={handleSelectScenario}
          >
            <Button
              size="lg"
              className="h-11 w-full sm:max-w-[212px]"
              onClick={exploring ? handleSkipConfirm : goNext}
              disabled={isSkipping || !canProceed()}
            >
              {t('wizard.next')}
              <ArrowRight className="size-4" />
            </Button>
          </StepScenario>
        )}
        {currentStep === STEP.platform && (
          <StepPlatform
            adapters={adapters}
            selected={selectedAdapter}
            onSelect={setSelectedAdapter}
          />
        )}
        {currentStep === STEP.botConfig && (
          <StepBotConfig
            external={external}
            ownerBinding={!!scenario?.requires.owner_binding}
            adapterConfigItems={selectedAdapterConfig}
            adapterConfigValues={adapterConfig}
            onAdapterConfigChange={setAdapterConfig}
            selectedAdapterName={selectedAdapter}
            adapters={adapters}
            createdBotUuid={createdBotUuid}
            isSavingBot={isSavingBot}
            preparingDefault={preparingDefault}
            defaultPreparationProgress={defaultPreparationProgress}
            botSaved={botSaved}
            pageBotPreviewRequest={pageBotPreviewRequest}
            messageReceived={messageReceived}
            onMessageReceived={handleMessageReceived}
            onSaveBot={handleSaveBot}
            webhookUrl={webhookUrl}
            extraWebhookUrl={extraWebhookUrl}
          />
        )}
        {currentStep === STEP.aiEngine && (
          <StepAIEngine
            allowExternal={selectedScenario === CUSTOM_SCENARIO}
            choice={aiChoice}
            onChoiceChange={setModelChoice}
            onOwnModelSelectionChange={setOwnModelSelection}
            runnerOptions={runnerOptions.filter(
              (runner) => runner.name !== LOCAL_AGENT_RUNNER_ID,
            )}
            marketplaceRunners={marketplaceRunners.filter(
              (plugin) =>
                marketplacePluginId(plugin) !== 'langbot-team/LocalAgent',
            )}
            installedPluginIds={installedPluginIds}
            runnerPluginStatuses={runnerPluginStatuses}
            runnerPluginDescriptions={runnerPluginDescriptions}
            isRunnerCatalogLoading={isRunnerCatalogLoading}
            runnerCatalogError={runnerCatalogError}
            installingRunnerPluginId={installingRunnerPluginId}
            runnerInstallError={runnerInstallError}
            runnerInstallProgress={runnerInstallProgress}
            selected={selectedRunner}
            onSelect={handleSelectRunner}
            onInstall={handleInstallRunner}
            onRetryCatalog={loadRunnerCatalog}
            runnerConfigItems={selectedRunnerConfigItems}
            runnerConfigValues={runnerConfig}
            onRunnerConfigChange={setRunnerConfig}
          />
        )}
        {currentStep === STEP.setup &&
          scenario &&
          createdBotUuid &&
          createdPipelineUuid && (
            <StepScenarioSetup
              scenario={scenario}
              botUuid={createdBotUuid}
              pipelineUuid={createdPipelineUuid}
              value={scenarioAnswers}
              onChange={handleScenarioAnswersChange}
              previewState={scenarioPreview}
              onPreviewStateChange={setScenarioPreview}
              acknowledged={dangerAcknowledged}
              onAcknowledgedChange={setDangerAcknowledged}
            />
          )}
        {currentStep === STEP.setup &&
          !scenario &&
          (scenarios === null ? (
            <LoadingSpinner text={t('wizard.loading')} />
          ) : (
            <div className="mx-auto flex max-w-md flex-col items-center gap-3 py-10 text-center text-sm">
              <CircleAlert className="size-5 text-destructive" />
              <p>{t('wizard.scenario.loadError')}</p>
              <Button variant="outline" size="sm" onClick={retryScenarios}>
                {t('common.retry')}
              </Button>
            </div>
          ))}
        {currentStep === STEP.done && (
          <StepDone
            endWizard={endWizard}
            botUuid={createdBotUuid}
            pipelineUuid={createdPipelineUuid}
            scenario={usesScenario ? scenario : null}
            applied={appliedScenario}
            scenarioAnswers={scenarioAnswers}
            preview={
              scenarioPreview.status === 'ready'
                ? scenarioPreview.preview
                : null
            }
            botName={botName}
            scenarioId={selectedScenario}
          />
        )}
      </div>

      {/* Footer navigation */}
      {currentStep > STEP.scenario && currentStep < STEP.done && (
        <div
          className={cn(
            'mx-auto flex w-full max-w-[1072px] shrink-0 items-center justify-between gap-2 px-4 py-3 sm:px-6 sm:py-4 [&>button]:h-auto [&>button]:min-h-11 [&>button]:shrink [&>button]:whitespace-normal',
            currentStep === STEP.platform && 'max-sm:flex-wrap',
          )}
        >
          <Button
            variant="ghost"
            onClick={goPrev}
            disabled={
              isSavingBot ||
              isSubmitting ||
              isCreatingBot ||
              isApplyingScenario ||
              !!installingRunnerPluginId
            }
          >
            <ArrowLeft className="size-4" />
            {t('wizard.prev')}
          </Button>

          {currentStep === STEP.platform && platform && (
            <span className="order-first flex w-full min-w-0 items-center justify-center gap-2 text-sm font-medium sm:order-none sm:w-auto">
              <AdapterIcon
                name={platform.name}
                className="size-6 shrink-0 rounded-md object-contain"
              />
              <span className="truncate">
                {extractI18nObject(platform.label)}
              </span>
              {platformDocs && (
                <a
                  href={platformDocs}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex shrink-0 items-center gap-1 text-xs text-(--lb-link) hover:underline"
                >
                  {t('bots.viewAdapterDocs')}
                  <ArrowUpRight className="size-3.5" />
                </a>
              )}
            </span>
          )}
          {currentStep === STEP.setup ? (
            <Button
              onClick={() => void handleApplyScenario()}
              disabled={!canProceed() || isApplyingScenario}
              data-testid="wizard-scenario-apply"
            >
              {isApplyingScenario && (
                <Loader2 className="w-4 h-4 mr-1.5 animate-spin" />
              )}
              {t('wizard.scenario.apply')}
            </Button>
          ) : currentStep === STEP.platform ? (
            <Button
              onClick={handleCreateBot}
              disabled={!canProceed() || isCreatingBot}
            >
              {isCreatingBot && (
                <Loader2 className="w-4 h-4 mr-1.5 animate-spin" />
              )}
              {t('wizard.confirmCreateBot')}
              <ArrowRight className="w-4 h-4 ml-1.5" />
            </Button>
          ) : currentStep === STEP.botConfig || external ? (
            <Button onClick={goNext} disabled={!canProceed()}>
              {t('wizard.next')}
              <ArrowRight className="w-4 h-4 ml-1.5" />
            </Button>
          ) : (
            <Button
              onClick={handleFinish}
              disabled={!canProceed() || isSubmitting}
            >
              {isSubmitting && (
                <Loader2 className="w-4 h-4 mr-1.5 animate-spin" />
              )}
              {usesScenario
                ? aiChoice === 'own-model'
                  ? t('wizard.aiEngine.useModelAndContinue')
                  : t('wizard.next')
                : aiChoice === 'more-features'
                  ? t('wizard.step.done')
                  : aiChoice === 'own-model'
                    ? t('wizard.aiEngine.finishWithModel')
                    : t('wizard.finish')}
            </Button>
          )}
        </div>
      )}

      {/* Skip confirmation dialog */}
      <Dialog open={showSkipConfirm} onOpenChange={setShowSkipConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('wizard.skip')}</DialogTitle>
            <DialogDescription>
              {t('wizard.skipConfirmMessage')}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowSkipConfirm(false)}
              disabled={isSkipping}
            >
              {t('common.cancel')}
            </Button>
            <Button onClick={handleSkipConfirm} disabled={isSkipping}>
              {isSkipping && (
                <Loader2 className="w-4 h-4 mr-1.5 animate-spin" />
              )}
              {t('wizard.skip')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Platform selection
// ---------------------------------------------------------------------------

function StepPlatform({
  adapters,
  selected,
  onSelect,
}: {
  adapters: Adapter[];
  selected: string | null;
  onSelect: (name: string) => void;
}) {
  const { t } = useTranslation();
  const [showLegacy, setShowLegacy] = useState(false);
  const [search, setSearch] = useState('');
  const query = search.trim().toLowerCase();
  const messageAdapters = useMemo(
    () =>
      Array.from(
        new Map(adapters.map((adapter) => [adapter.name, adapter])).values(),
      ).filter(adapterSupportsMessages),
    [adapters],
  );
  const matches = messageAdapters.filter((adapter) =>
    [adapter.name, ...Object.values(adapter.label)].some((name) =>
      name?.toLowerCase().includes(query),
    ),
  );
  const groups = groupByCategory(
    matches
      .filter((item) => !item.spec.legacy)
      .map((item) => ({
        ...item,
        categories: item.spec.categories,
      })),
  );
  const legacy = matches.filter((item) => item.spec.legacy);
  const expanded = showLegacy || !!query;
  const renderAdapters = (items: Adapter[]) => (
    <div className="grid grid-cols-2 gap-3 md:grid-cols-3 lg:grid-cols-4">
      {items.map((adapter) => {
        const active = selected === adapter.name;
        const label = extractI18nObject(adapter.label);
        const description = adapter.description
          ? extractI18nObject(adapter.description).trim()
          : '';
        return (
          <div
            key={adapter.name}
            className={cn(
              'relative flex h-24 min-w-0 items-center rounded-2xl border border-transparent bg-muted px-2 sm:h-16 sm:gap-1 sm:pl-3 transition-colors hover:border-(--lb-active-border) focus-within:ring-2 focus-within:ring-ring',
              active && 'border-(--lb-active-border) bg-(--lb-selection)',
            )}
          >
            <button
              type="button"
              aria-description={description || undefined}
              aria-pressed={active}
              onClick={() => onSelect(adapter.name)}
              className="flex min-w-0 flex-1 cursor-pointer flex-col items-center gap-2 text-sm font-medium outline-none after:absolute after:inset-0 sm:flex-row sm:gap-2.5 sm:text-left"
            >
              <AdapterIcon
                name={adapter.name}
                className={cn(
                  'size-8 shrink-0 rounded-lg object-contain',
                  adapter.spec.legacy && 'grayscale',
                )}
              />
              <span className="max-w-full truncate">{label}</span>
              {active && (
                <span className="absolute -top-1 -left-1 grid size-5 place-items-center rounded-full bg-primary text-primary-foreground">
                  <Check className="size-3.5" strokeWidth={3} />
                </span>
              )}
            </button>
            <Tooltip delayDuration={150} disableHoverableContent>
              <TooltipTrigger
                type="button"
                aria-label={label + ' · ' + t('common.description')}
                onPointerDown={(event) => {
                  // Let the shared trigger toggle on tap without Radix closing first.
                  if (event.pointerType === 'touch') event.preventDefault();
                }}
                onPointerLeave={(event) => {
                  if (event.pointerType === 'touch') event.preventDefault();
                }}
                className="absolute top-1 right-1 grid size-8 shrink-0 cursor-help place-items-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring sm:relative sm:inset-auto sm:size-6"
              >
                <Info className="size-3.5" />
              </TooltipTrigger>
              <TooltipContent
                sideOffset={5}
                collisionPadding={12}
                onPointerDownOutside={(event) => {
                  // A second tap on the trigger is a toggle, not an outside dismissal.
                  if (
                    event.target instanceof Element &&
                    event.target.closest('[data-slot="tooltip-trigger"]')
                  )
                    event.preventDefault();
                }}
                className="max-w-[min(18rem,calc(100vw-24px))] text-sm leading-5 [overflow-wrap:anywhere]"
              >
                <span className="mb-0.5 flex flex-wrap items-center gap-x-2">
                  <span className="font-semibold">{label}</span>
                  {adapter.spec.community_maintained && (
                    <span className="rounded bg-current/15 px-1.5 text-xs">
                      {t('bots.communityMaintainedBadge')}
                    </span>
                  )}
                </span>
                {description}
              </TooltipContent>
            </Tooltip>
          </div>
        );
      })}
    </div>
  );

  return (
    <div className="mx-auto max-w-5xl space-y-5">
      <h2 className="text-center text-2xl font-semibold tracking-tight">
        {t('botUx.platform')}
      </h2>
      <div className="relative mx-auto max-w-md">
        <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
        <Input
          type="search"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          placeholder={t('wizard.platform.search')}
          aria-label={t('wizard.platform.search')}
          className="h-10 rounded-xl pl-9 shadow-none"
        />
      </div>
      {!matches.length && (
        <p
          role="status"
          className="py-8 text-center text-sm text-muted-foreground"
        >
          {t('bots.noMatchingAdapters')}
        </p>
      )}
      {groups.map((group) => (
        <section
          key={group.categoryId ?? 'uncategorized'}
          className="space-y-3"
        >
          {group.categoryId && (
            <h3 className="text-sm font-medium text-muted-foreground">
              {getCategoryLabel(t, group.categoryId)}
            </h3>
          )}
          {renderAdapters(group.items)}
        </section>
      ))}
      {legacy.length > 0 && (
        <section className="space-y-3">
          <button
            type="button"
            aria-expanded={expanded}
            disabled={!!query}
            onClick={() => setShowLegacy((v) => !v)}
            className="flex items-center gap-2 text-sm text-muted-foreground hover:text-foreground enabled:cursor-pointer"
          >
            {expanded ? (
              <ChevronDown className="size-4" />
            ) : (
              <ChevronRight className="size-4" />
            )}
            {t('bots.legacyAdapters')} ({legacy.length})
          </button>
          {expanded && (
            <>
              <p className="text-xs text-muted-foreground">
                {t('bots.legacyAdaptersHint')}
              </p>
              {renderAdapters(legacy)}
            </>
          )}
        </section>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Bot settings and connection test
// ---------------------------------------------------------------------------

function PageBotFloatingWidget({
  botUuid,
  title,
  testNotice,
  openRequest,
}: {
  botUuid: string;
  title?: string;
  testNotice: string;
  openRequest: number;
}) {
  const { t } = useTranslation();
  useEffect(() => {
    const script = document.createElement('script');
    const backendUrl = backendClient.getBaseUrl().replace(/\/$/, '');
    script.src = `${backendUrl}/api/v1/embed/${botUuid}/widget.js?preview=wizard&v=${Date.now()}`;
    script.dataset.title = title || 'LangBot';
    script.dataset.testNotice = testNotice;
    script.dataset.autoOpen = 'true';
    script.onerror = () =>
      toast.error(t('wizard.botConfig.pageBotPreviewFailed'), {
        id: `wizard-page-bot-${botUuid}`,
      });
    document.body.appendChild(script);

    return () => {
      script.onerror = null;
      script.remove();
      const root = document.getElementById('langbot-widget-root') as
        | (HTMLElement & {
            langbotDestroy?: () => void;
            langbotOpen?: () => void;
          })
        | null;
      if (root?.langbotDestroy) {
        root.langbotDestroy();
      } else {
        root?.remove();
      }
    };
  }, [botUuid, testNotice, title, openRequest, t]);

  return null;
}

function StepBotConfig({
  external,
  ownerBinding,
  adapterConfigItems,
  adapterConfigValues,
  onAdapterConfigChange,
  selectedAdapterName,
  adapters,
  createdBotUuid,
  isSavingBot,
  preparingDefault,
  defaultPreparationProgress,
  botSaved,
  pageBotPreviewRequest,
  messageReceived,
  onMessageReceived,
  onSaveBot,
  webhookUrl,
  extraWebhookUrl,
}: {
  external: boolean;
  ownerBinding: boolean;
  adapterConfigItems: IDynamicFormItemSchema[];
  adapterConfigValues: Record<string, unknown>;
  onAdapterConfigChange: (v: Record<string, unknown>) => void;
  selectedAdapterName: string | null;
  adapters: Adapter[];
  createdBotUuid: string | null;
  isSavingBot: boolean;
  preparingDefault: boolean;
  defaultPreparationProgress: number;
  botSaved: boolean;
  pageBotPreviewRequest: number;
  messageReceived: boolean;
  onMessageReceived: () => void;
  onSaveBot: () => void;
  webhookUrl: string;
  extraWebhookUrl: string;
}) {
  const { t } = useTranslation();
  const [testMessage, setTestMessage] = useState(
    t('wizard.botConfig.httpTestDefaultMessage'),
  );
  const [isSendingTest, setIsSendingTest] = useState(false);

  const adapterLabel = useMemo(() => {
    const a = adapters.find((ad) => ad.name === selectedAdapterName);
    return a ? extractI18nObject(a.label) : (selectedAdapterName ?? '');
  }, [adapters, selectedAdapterName]);

  const webhookModeEnabled = useMemo(
    () =>
      isWebhookModeEnabled(adapterConfigItems, adapterConfigValues) &&
      Boolean(webhookUrl),
    [adapterConfigItems, adapterConfigValues, webhookUrl],
  );
  const verified = botSaved && messageReceived;
  const privateMessage =
    ownerBinding &&
    selectedAdapterName !== 'web_page_bot' &&
    selectedAdapterName !== 'http_bot';
  const statusPanel = useRef<HTMLElement>(null);
  useEffect(() => {
    if (botSaved && window.matchMedia('(max-width: 1023px)').matches) {
      statusPanel.current?.scrollIntoView({ block: 'start' });
    }
  }, [botSaved]);
  const docUrl = getAdapterDocUrl(
    adapters.find((a) => a.name === selectedAdapterName)?.spec.help_links,
    i18n.language,
  );
  const logDetails = useRef<HTMLDetailsElement>(null);
  const [hasLogError, setHasLogError] = useState(false);

  // Stable callback ref
  const onAdapterConfigRef = useRef(onAdapterConfigChange);
  onAdapterConfigRef.current = onAdapterConfigChange;
  const stableAdapterConfigCb = useCallback(
    (val: object) => onAdapterConfigRef.current(val as Record<string, unknown>),
    [],
  );

  const copyWebhookUrl = useCallback(async () => {
    if (!webhookUrl) return;
    await navigator.clipboard.writeText(webhookUrl);
    toast.success(t('common.copySuccess'));
  }, [t, webhookUrl]);

  const sendHttpBotTest = useCallback(async () => {
    if (!createdBotUuid || !testMessage.trim()) return;
    setIsSendingTest(true);
    try {
      await backendClient.testHttpBotInbound(
        createdBotUuid,
        testMessage.trim(),
      );
      toast.success(t('wizard.botConfig.httpTestAccepted'));
    } catch (error) {
      toast.error(
        t('wizard.botConfig.httpTestFailed', {
          error: getErrorMessage(error),
        }),
      );
    } finally {
      setIsSendingTest(false);
    }
  }, [createdBotUuid, testMessage, t]);

  return (
    <div className="max-w-5xl mx-auto space-y-6">
      {selectedAdapterName === 'web_page_bot' && botSaved && createdBotUuid && (
        <PageBotFloatingWidget
          botUuid={createdBotUuid}
          title={
            typeof adapterConfigValues.title === 'string'
              ? adapterConfigValues.title
              : undefined
          }
          testNotice={t('wizard.botConfig.pageBotTestNotice')}
          openRequest={pageBotPreviewRequest}
        />
      )}

      <div className="text-center">
        <h2 className="text-2xl font-semibold tracking-tight">
          {t('wizard.botConfig.title')}
        </h2>
      </div>

      <div className="grid items-start gap-5 lg:grid-cols-[minmax(0,1fr)_22rem]">
        <Card className="min-w-0 gap-5 py-5">
          <CardHeader className="flex items-center justify-between gap-2 px-4 sm:px-6">
            <div className="flex min-w-0 items-center gap-2.5">
              {selectedAdapterName && (
                <AdapterIcon
                  name={selectedAdapterName}
                  className="size-8 shrink-0 rounded-lg"
                />
              )}
              <CardTitle
                title={adapterLabel}
                className="truncate text-sm leading-snug sm:text-base"
              >
                {t('wizard.config.platformConfig', { platform: adapterLabel })}
              </CardTitle>
            </div>
            {docUrl && (
              <a
                href={docUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex shrink-0 items-center gap-1 text-xs text-(--lb-link) hover:underline"
              >
                {t('bots.viewAdapterDocs')}
                <ArrowUpRight className="size-3.5" />
              </a>
            )}
          </CardHeader>
          {adapterConfigItems.length > 0 && (
            <CardContent className="px-4 sm:px-6">
              <DynamicFormComponent
                itemConfigList={adapterConfigItems}
                initialValues={adapterConfigValues as Record<string, object>}
                onSubmit={stableAdapterConfigCb}
                systemContext={{
                  is_wizard: true,
                  webhook_url: webhookUrl,
                  onebot_ws_url: webhookUrl
                    ? webhookUrl.replace(/^http/, 'ws').replace(/\/$/, '') +
                      '/onebot/v11/ws'
                    : '',
                  extra_webhook_url: extraWebhookUrl,
                  outbound_ips: systemInfo.outbound_ips,
                }}
              />
            </CardContent>
          )}
        </Card>

        <aside
          ref={statusPanel}
          className={cn(
            'min-w-0 space-y-3 lg:sticky lg:top-0',
            botSaved && 'order-first lg:order-none',
          )}
        >
          <Card className="gap-4 p-5">
            <div
              className="flex flex-col items-center gap-3 text-center"
              role="status"
            >
              {botSaved && !verified && privateMessage ? (
                <ScenarioArt id="personal-agent" className="h-20" />
              ) : (
                <div
                  aria-hidden="true"
                  className={cn(
                    'flex h-20 sm:h-24 w-full items-center justify-center rounded-xl',
                    verified
                      ? 'bg-emerald-500/5 text-emerald-600 dark:text-emerald-400'
                      : 'bg-(--lb-selection) text-(--lb-link)',
                  )}
                >
                  {selectedAdapterName && (
                    <div className="grid size-12 place-items-center rounded-2xl bg-muted">
                      <AdapterIcon
                        name={selectedAdapterName}
                        className="size-8 rounded-lg"
                      />
                    </div>
                  )}
                  <span className="w-9 border-t-2 border-dotted border-current opacity-60" />
                  <span className="grid size-8 place-items-center rounded-full bg-background">
                    {verified ? (
                      <Check className="size-5" strokeWidth={3} />
                    ) : botSaved ? (
                      <Loader2 className="size-4 motion-safe:animate-spin" />
                    ) : (
                      <MessageCircle className="size-4" />
                    )}
                  </span>
                  <span className="w-9 border-t-2 border-dotted border-current opacity-60" />
                  <BrandMark
                    symbol
                    className="size-12 rounded-2xl bg-card p-2"
                  />
                </div>
              )}
              <div className="space-y-1.5">
                <h3
                  className={cn(
                    'font-semibold',
                    verified && 'text-emerald-700 dark:text-emerald-400',
                  )}
                >
                  {verified
                    ? t('wizard.botConfig.messageReceived')
                    : botSaved
                      ? t('wizard.botConfig.awaitingTest')
                      : t('wizard.botConfig.testConnection')}
                </h3>
                {!botSaved ? (
                  <p className="text-balance text-sm leading-relaxed text-muted-foreground">
                    {t('wizard.botConfig.beforeTest')}
                  </p>
                ) : (
                  !verified &&
                  (selectedAdapterName === 'web_page_bot' ? (
                    <p className="text-sm">
                      {t('wizard.botConfig.pageBotTestPrompt')}
                    </p>
                  ) : selectedAdapterName === 'http_bot' ? (
                    <p className="text-sm">
                      {t('wizard.botConfig.httpTestPrompt')}
                    </p>
                  ) : (
                    <>
                      {webhookModeEnabled && (
                        <p className="text-sm">
                          {t('wizard.botConfig.webhookTestPrompt')}
                        </p>
                      )}
                      {privateMessage ? (
                        <p data-testid="wizard-owner-hint" className="text-sm">
                          {t('wizard.scenario.ownerHintTitle')}
                        </p>
                      ) : (
                        !webhookModeEnabled && (
                          <p className="text-sm">
                            {t('wizard.botConfig.waitingForMessage')}
                          </p>
                        )
                      )}
                    </>
                  ))
                )}
              </div>
            </div>
            {botSaved && !verified && hasLogError && (
              <p
                role="alert"
                className="flex items-start gap-2 rounded-lg bg-destructive/5 px-3 py-2 text-xs leading-relaxed text-destructive"
              >
                <CircleAlert className="mt-0.5 size-4 shrink-0" />
                {t('wizard.botConfig.checkSettings')}
              </p>
            )}
            {verified && !external && userInfo?.account_type !== 'space' && (
              <div className="flex gap-2 rounded-lg bg-amber-500/10 p-3 text-xs leading-relaxed text-amber-800 dark:text-amber-200">
                <AlertTriangle className="mt-0.5 size-4 shrink-0" />
                <p>
                  {t('wizard.botConfig.messageReceivedLocalAccountWarning')}
                </p>
              </div>
            )}
            {botSaved && !verified && webhookModeEnabled && (
              <div className="mt-3 space-y-3">
                <div className="flex items-center gap-2">
                  <code className="min-w-0 flex-1 overflow-hidden text-ellipsis whitespace-nowrap rounded-md bg-background px-2.5 py-2 text-xs">
                    {webhookUrl}
                  </code>
                  <Button
                    type="button"
                    variant="outline"
                    size="icon"
                    className="size-9 shrink-0"
                    onClick={copyWebhookUrl}
                    title={t('common.copy')}
                  >
                    <Copy className="size-4" />
                  </Button>
                </div>

                {selectedAdapterName === 'http_bot' && (
                  <div className="flex flex-col gap-2 sm:flex-row lg:flex-col">
                    <Input
                      value={testMessage}
                      onChange={(event) => setTestMessage(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter') void sendHttpBotTest();
                      }}
                      aria-label={t('wizard.botConfig.httpTestDefaultMessage')}
                      className="min-w-0 bg-background"
                    />
                    <Button
                      type="button"
                      onClick={() => void sendHttpBotTest()}
                      disabled={isSendingTest || !testMessage.trim()}
                      className="shrink-0"
                    >
                      {isSendingTest ? (
                        <Loader2 className="mr-1.5 size-4 animate-spin" />
                      ) : (
                        <Send className="mr-1.5 size-4" />
                      )}
                      {t('wizard.botConfig.sendHttpTest')}
                    </Button>
                  </div>
                )}
              </div>
            )}
            <div className="space-y-2">
              <Button
                variant={botSaved ? 'outline' : 'default'}
                onClick={onSaveBot}
                disabled={isSavingBot}
                className={cn(
                  'relative w-full shrink-0 overflow-hidden',
                  preparingDefault &&
                    'bg-primary text-primary-foreground disabled:opacity-100',
                )}
                aria-busy={isSavingBot}
                aria-live="polite"
              >
                {preparingDefault && (
                  <span
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-y-0 left-0 bg-white/20 transition-[width] duration-300 motion-reduce:transition-none"
                    style={{ width: `${defaultPreparationProgress}%` }}
                  />
                )}
                <span className="relative flex min-w-0 items-center justify-center gap-2">
                  {isSavingBot && (
                    <Loader2 className="size-4 shrink-0 animate-spin" />
                  )}
                  <span className="truncate">
                    {preparingDefault
                      ? t('wizard.aiEngine.preparingDefault')
                      : botSaved
                        ? t('wizard.botConfig.resaveBot')
                        : t('wizard.botConfig.saveBot')}
                  </span>
                  {preparingDefault && (
                    <span className="shrink-0 tabular-nums">
                      {defaultPreparationProgress}%
                    </span>
                  )}
                </span>
              </Button>

              {!botSaved && !external && (
                <p className="text-center text-xs leading-relaxed text-muted-foreground">
                  {t('wizard.aiEngine.autoConfirmPermissions')}
                </p>
              )}
            </div>
          </Card>
          {createdBotUuid && (
            <details
              ref={logDetails}
              className="group/log rounded-xl bg-muted/50"
            >
              <summary className="flex cursor-pointer list-none items-center gap-2 rounded-xl px-4 py-3 text-sm text-muted-foreground hover:text-foreground [&::-webkit-details-marker]:hidden">
                <ScrollText className="size-4" />
                {t('bots.viewDetailedLogs')}
                <ChevronDown className="ml-auto size-4 group-open/log:rotate-180" />
              </summary>
              {/* Keep the listener mounted while details are closed so verification continues. */}
              <div className="h-[min(35vh,22rem)] px-3 pb-3 [overflow-wrap:anywhere]">
                <BotLogListComponent
                  key={createdBotUuid}
                  botId={createdBotUuid}
                  autoExpandImages
                  hideToolbar
                  onMessageReceived={onMessageReceived}
                  onLogUpdate={({ error, imageId }) => {
                    setHasLogError(error);
                    if (
                      imageId !== undefined &&
                      !verified &&
                      logDetails.current
                    )
                      logDetails.current.open = true;
                  }}
                />
              </div>
            </details>
          )}
        </aside>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// AI engine selection and configuration
// ---------------------------------------------------------------------------

const RUNNER_INSTALL_STAGE_LABELS: Record<InstallStage, string> = {
  [InstallStage.CHECKING]: 'plugins.installProgress.checkingUpdate',
  [InstallStage.DOWNLOADING]: 'plugins.installProgress.downloading',
  [InstallStage.VALIDATING]: 'plugins.installProgress.validating',
  [InstallStage.INSTALLING_DEPS]: 'plugins.installProgress.installingDeps',
  [InstallStage.INITIALIZING]: 'plugins.installProgress.activating',
  [InstallStage.LAUNCHING]: 'plugins.installProgress.activating',
  [InstallStage.DONE]: 'plugins.installProgress.completed',
  [InstallStage.ERROR]: 'plugins.installProgress.failed',
};

function RunnerStatusBadge({ status }: { status?: RunnerPluginStatus }) {
  const { t } = useTranslation();
  if (status !== 'debug') return null;
  return (
    <Badge
      variant="outline"
      className="w-fit shrink-0 border-orange-400 text-xs font-normal text-orange-400"
    >
      <Bug className="size-3" />
      {t('plugins.debugging')}
    </Badge>
  );
}

function runnerPluginId(runner: string) {
  return runner
    .replace(/^plugin:/, '')
    .split('/')
    .slice(0, 2)
    .join('/');
}

function InstalledRunnerIcon({
  author,
  name,
}: {
  author: string;
  name: string;
}) {
  const iconURL = useInstalledPluginIcon(author, name);

  if (!iconURL) {
    return (
      <Blocks className="size-10 shrink-0 rounded-xl bg-muted p-2 text-muted-foreground" />
    );
  }

  return (
    <img
      src={iconURL}
      alt=""
      className="size-10 shrink-0 rounded-xl bg-muted object-cover"
    />
  );
}

function StepAIEngine({
  allowExternal,
  choice,
  onChoiceChange,
  onOwnModelSelectionChange,
  runnerOptions,
  marketplaceRunners,
  installedPluginIds,
  runnerPluginStatuses,
  runnerPluginDescriptions,
  isRunnerCatalogLoading,
  runnerCatalogError,
  installingRunnerPluginId,
  runnerInstallError,
  runnerInstallProgress,
  selected,
  onSelect,
  onInstall,
  onRetryCatalog,
  runnerConfigItems,
  runnerConfigValues,
  onRunnerConfigChange,
}: {
  allowExternal: boolean;
  choice: AIChoice;
  onChoiceChange: (choice: AIChoice) => void;
  onOwnModelSelectionChange: (selection: OwnModelSelection | null) => void;
  runnerOptions: { name: string; label: { en_US: string; zh_Hans: string } }[];
  marketplaceRunners: PluginV4[];
  installedPluginIds: string[];
  runnerPluginStatuses: Record<string, RunnerPluginStatus>;
  runnerPluginDescriptions: Record<string, I18nObject>;
  isRunnerCatalogLoading: boolean;
  runnerCatalogError: boolean;
  installingRunnerPluginId: string | null;
  runnerInstallError: string | null;
  runnerInstallProgress: Record<string, RunnerInstallProgress>;
  selected: string | null;
  onSelect: (name: string | null) => void;
  onInstall: (plugin: PluginV4) => void;
  onRetryCatalog: () => void;
  runnerConfigItems: IDynamicFormItemSchema[];
  runnerConfigValues: Record<string, unknown>;
  onRunnerConfigChange: (v: Record<string, unknown>) => void;
}) {
  const { t } = useTranslation();

  // Stable callback ref
  const onRunnerConfigRef = useRef(onRunnerConfigChange);
  onRunnerConfigRef.current = onRunnerConfigChange;
  const stableRunnerConfigCb = useCallback(
    (val: object) => onRunnerConfigRef.current(val as Record<string, unknown>),
    [],
  );

  const runnerLabel = useMemo(() => {
    const r = runnerOptions.find((o) => o.name === selected);
    return r ? extractI18nObject(r.label) : (selected ?? '');
  }, [runnerOptions, selected]);

  const marketplaceRunnerIds = useMemo(
    () => new Set(marketplaceRunners.map(marketplacePluginId)),
    [marketplaceRunners],
  );
  const standaloneRunnerOptions = useMemo(
    () =>
      runnerOptions.filter((option) => {
        if (!option.name.startsWith('plugin:')) return true;
        const pluginId = option.name.slice('plugin:'.length).split('/');
        return !marketplaceRunnerIds.has(`${pluginId[0]}/${pluginId[1]}`);
      }),
    [marketplaceRunnerIds, runnerOptions],
  );

  const orderedRunnerEntries = useMemo(() => {
    const installedIds = new Set([
      ...installedPluginIds,
      ...Object.keys(runnerPluginStatuses),
      ...runnerOptions.map((option) => runnerPluginId(option.name)),
    ]);
    const entries: (
      | { kind: 'marketplace'; plugin: PluginV4; installed: boolean }
      | {
          kind: 'local';
          option: (typeof runnerOptions)[number];
          installed: boolean;
        }
    )[] = [
      ...marketplaceRunners.map((plugin) => ({
        kind: 'marketplace' as const,
        plugin,
        installed: installedIds.has(marketplacePluginId(plugin)),
      })),
      ...standaloneRunnerOptions.map((option) => ({
        kind: 'local' as const,
        option,
        installed: true,
      })),
    ];
    return entries.sort((a, b) => Number(b.installed) - Number(a.installed));
  }, [
    marketplaceRunners,
    standaloneRunnerOptions,
    installedPluginIds,
    runnerPluginStatuses,
    runnerOptions,
  ]);

  const allChoices = [
    {
      id: 'more-features' as const,
      icon: Blocks,
      title: t('wizard.aiEngine.moreFeaturesTitle'),
      description: t('wizard.aiEngine.moreFeaturesDescription'),
    },
    {
      id: 'external' as const,
      icon: Cable,
      title: t('wizard.aiEngine.externalTitle'),
      description: t('wizard.aiEngine.externalDescription'),
    },
    {
      id: 'own-model' as const,
      icon: Settings2,
      title: t('wizard.aiEngine.ownModelTitle'),
      description: t('wizard.aiEngine.ownModelDescription'),
    },
  ];
  // Scenario presets configure the built-in agent; external Runners skip them.
  const choices = allowExternal
    ? allChoices
    : allChoices.filter((item) => item.id !== 'external');

  if (choice === 'own-model') {
    return (
      <div
        key="ai-engine-own-model"
        className="w-full animate-in fade-in-0 slide-in-from-right-4 duration-300 ease-out motion-reduce:animate-none"
      >
        <OwnModelSetup
          onBack={() => onChoiceChange('more-features')}
          onSelectionChange={onOwnModelSelectionChange}
        />
      </div>
    );
  }

  if (choice !== 'external') {
    return (
      <div
        key="ai-engine-choices"
        className="mx-auto flex min-h-full max-w-4xl flex-col justify-center gap-7 py-4 md:pb-16"
      >
        <h2 className="text-center text-2xl font-semibold tracking-tight">
          {t('wizard.aiEngine.title')}
        </h2>
        <ToggleGroup
          type="single"
          value={choice}
          onValueChange={(value) => {
            if (value) onChoiceChange(value as AIChoice);
          }}
          aria-label={t('wizard.aiEngine.title')}
          variant="outline"
          spacing={3}
          className={cn(
            'grid w-full grid-cols-1 items-stretch gap-3',
            choices.length === 3
              ? 'md:grid-cols-3'
              : 'mx-auto max-w-xl md:grid-cols-2',
          )}
        >
          {choices.map((item) => {
            const Icon = item.icon;
            return (
              <ToggleGroupItem
                key={item.id}
                value={item.id}
                aria-label={item.title}
                className="group relative h-auto w-full cursor-pointer justify-start gap-4 rounded-2xl border border-transparent bg-muted p-5 pr-9 text-left whitespace-normal shadow-none hover:border-(--lb-active-border) md:pr-5 hover:bg-card hover:text-foreground data-[state=on]:border-(--lb-active-border) data-[state=on]:bg-card data-[state=on]:text-foreground data-[state=on]:shadow-(--lb-shadow-selected-card) md:min-h-48 md:flex-col md:justify-center md:text-center dark:data-[state=on]:bg-card"
              >
                <span className="grid size-12 shrink-0 place-items-center rounded-2xl bg-muted text-muted-foreground group-data-[state=on]:bg-(--lb-selection) group-data-[state=on]:text-(--lb-link)">
                  <Icon className="size-6" />
                </span>
                <span className="min-w-0 space-y-1.5">
                  <span className="block text-base font-semibold">
                    {item.title}
                  </span>
                  <span className="block text-sm font-normal text-muted-foreground">
                    {item.description}
                  </span>
                </span>
                <span
                  aria-hidden
                  className="absolute top-3 right-3 hidden size-5 items-center justify-center rounded-full bg-primary text-primary-foreground group-data-[state=on]:flex"
                >
                  <Check className="size-3.5" strokeWidth={3} />
                </span>
              </ToggleGroupItem>
            );
          })}
        </ToggleGroup>
      </div>
    );
  }

  // The catalog is shared by the picker and the configuration sidebar.
  const runnerCatalog = (
    <div className="space-y-4">
      {runnerCatalogError && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 p-4">
          <div className="flex items-start gap-3">
            <CircleAlert className="mt-0.5 size-5 shrink-0 text-destructive" />
            <div className="min-w-0 flex-1">
              <p className="text-sm font-medium">
                {t('wizard.aiEngine.catalogUnavailable')}
              </p>
              <p className="mt-1 text-sm text-muted-foreground">
                {t('wizard.aiEngine.catalogUnavailableDescription')}
              </p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="mt-3"
                onClick={onRetryCatalog}
              >
                <RefreshCw className="size-4" />
                {t('common.retry')}
              </Button>
            </div>
          </div>
        </div>
      )}

      {runnerInstallError && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
          {runnerInstallError}
        </div>
      )}

      {isRunnerCatalogLoading && marketplaceRunners.length === 0 && (
        <div className="flex min-h-32 items-center justify-center rounded-xl bg-muted/60">
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="size-4 animate-spin" />
            {t('wizard.aiEngine.loadingCatalog')}
          </div>
        </div>
      )}

      <p className="text-sm text-muted-foreground">
        {t('wizard.aiEngine.autoConfirmPermissions')}
      </p>
      <div
        className={cn(
          'grid grid-cols-1 gap-4',
          !selected && 'sm:grid-cols-2 lg:grid-cols-3',
        )}
      >
        {orderedRunnerEntries.map((entry) => {
          if (entry.kind === 'marketplace') {
            const plugin = entry.plugin;
            const pluginId = marketplacePluginId(plugin);
            const prefix = runnerPluginPrefix(plugin);
            const registeredOptions = runnerOptions.filter((option) =>
              option.name.startsWith(prefix),
            );
            const preferredOption =
              registeredOptions.find((option) =>
                option.name.endsWith('/default'),
              ) ?? registeredOptions[0];
            const isSelected = registeredOptions.some(
              (option) => option.name === selected,
            );
            const isInstalled = installedPluginIds.includes(pluginId);
            const isInstalling = installingRunnerPluginId === pluginId;
            const progress = runnerInstallProgress[pluginId];
            const progressLabel = progress
              ? t(RUNNER_INSTALL_STAGE_LABELS[progress.stage])
              : t('wizard.aiEngine.installing');
            const iconUrl =
              getCloudServiceClientSync().resolveMarketplaceIconURL(
                plugin.type,
                plugin.author,
                plugin.name,
                plugin.icon,
              );

            return (
              <Card
                key={pluginId}
                className={cn(
                  'flex flex-col gap-3 border border-transparent bg-muted py-4 shadow-none',
                  !selected && 'min-h-52',
                  isSelected &&
                    'border-(--lb-active-border) bg-(--lb-selection)',
                )}
              >
                <CardHeader className="flex flex-row items-start gap-3 px-4">
                  <img
                    src={iconUrl}
                    alt=""
                    className="size-10 shrink-0 rounded-xl bg-muted object-cover"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <CardTitle className="text-base">
                        {extractI18nObject(plugin.label) || plugin.name}
                      </CardTitle>
                      <RunnerStatusBadge
                        status={runnerPluginStatuses[pluginId]}
                      />
                    </div>
                    <CardDescription className="mt-1 break-all text-xs">
                      {plugin.author}/{plugin.name}
                    </CardDescription>
                  </div>
                </CardHeader>
                <CardContent className="flex flex-1 flex-col px-4">
                  <p className="line-clamp-3 text-sm text-muted-foreground">
                    {extractI18nObject(plugin.description)}
                  </p>
                  <div className="mt-auto pt-4">
                    {preferredOption ? (
                      <Button
                        type="button"
                        className="w-full"
                        variant={isSelected ? 'secondary' : 'outline'}
                        aria-pressed={isSelected}
                        onClick={() => {
                          if (!isSelected) onSelect(preferredOption.name);
                        }}
                      >
                        <Check className="size-4" />
                        {t('wizard.aiEngine.useInstalled')}
                      </Button>
                    ) : isInstalled ? (
                      <Button
                        type="button"
                        variant="outline"
                        disabled
                        className="w-full"
                      >
                        <CircleAlert className="size-4" />
                        {t('wizard.aiEngine.installedUnavailable')}
                      </Button>
                    ) : (
                      <Button
                        type="button"
                        className={cn(
                          'relative w-full overflow-hidden',
                          isInstalling && 'disabled:opacity-100',
                        )}
                        disabled={installingRunnerPluginId !== null}
                        aria-busy={isInstalling}
                        aria-live="polite"
                        title={isInstalling ? progressLabel : undefined}
                        onClick={() => onInstall(plugin)}
                      >
                        {isInstalling && (
                          <span
                            aria-hidden="true"
                            className="pointer-events-none absolute inset-y-0 left-0 bg-white/20 transition-[width] duration-300 motion-reduce:transition-none"
                            style={{ width: `${progress?.percent ?? 0}%` }}
                          />
                        )}
                        <span className="relative flex min-w-0 items-center justify-center gap-2">
                          {isInstalling ? (
                            <Loader2 className="size-4 animate-spin" />
                          ) : (
                            <Download className="size-4" />
                          )}
                          <span className="truncate">
                            {isInstalling
                              ? progressLabel
                              : progress?.stage === InstallStage.ERROR
                                ? `${t('plugins.installProgress.failed')} · ${t('common.retry')}`
                                : t('wizard.aiEngine.installAndContinue')}
                          </span>
                          {isInstalling && (
                            <span className="shrink-0 tabular-nums">
                              {progress?.percent ?? 0}%
                            </span>
                          )}
                        </span>
                      </Button>
                    )}
                  </div>
                </CardContent>
              </Card>
            );
          }
          const opt = entry.option;
          const pluginId = runnerPluginId(opt.name);
          const [author, name] = pluginId.split('/');
          const description = runnerPluginDescriptions[pluginId];
          const isSelected = selected === opt.name;
          return (
            <Card
              key={opt.name}
              className={cn(
                'flex flex-col gap-3 border border-transparent bg-muted py-4 shadow-none',
                !selected && 'min-h-52',
                isSelected && 'border-(--lb-active-border) bg-(--lb-selection)',
              )}
            >
              <CardHeader className="flex flex-row items-start gap-3 px-4">
                {author && name ? (
                  <InstalledRunnerIcon author={author} name={name} />
                ) : (
                  <Blocks className="size-10 shrink-0 rounded-xl bg-muted p-2 text-muted-foreground" />
                )}
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <CardTitle className="text-base">
                      {extractI18nObject(opt.label)}
                    </CardTitle>
                    <RunnerStatusBadge
                      status={runnerPluginStatuses[pluginId]}
                    />
                  </div>
                  <CardDescription className="mt-1 break-all text-xs">
                    {pluginId}
                  </CardDescription>
                </div>
              </CardHeader>
              <CardContent className="flex flex-1 flex-col px-4">
                {description && (
                  <p className="line-clamp-3 text-sm text-muted-foreground">
                    {extractI18nObject(description)}
                  </p>
                )}
                <div className="mt-auto pt-4">
                  <Button
                    type="button"
                    className="w-full"
                    variant={isSelected ? 'secondary' : 'outline'}
                    aria-pressed={isSelected}
                    onClick={() => {
                      if (!isSelected) onSelect(opt.name);
                    }}
                  >
                    <Check className="size-4" />
                    {t('wizard.aiEngine.useInstalled')}
                  </Button>
                </div>
              </CardContent>
            </Card>
          );
        })}
      </div>

      {!isRunnerCatalogLoading &&
        marketplaceRunners.length === 0 &&
        standaloneRunnerOptions.length === 0 &&
        !runnerCatalogError && (
          <div className="rounded-xl bg-muted/60 p-6 text-center">
            <p className="font-medium">
              {t('wizard.aiEngine.noMarketplaceRunners')}
            </p>
            <p className="mt-1 text-sm text-muted-foreground">
              {t('wizard.aiEngine.noMarketplaceRunnersDescription')}
            </p>
          </div>
        )}

      <div className="flex justify-center">
        <Button variant="outline" size="sm" asChild>
          <a
            href={spaceLink(
              'https://space.langbot.app/market?type=plugin&component=Runner',
              'wizard_runner',
            )}
            target="_blank"
            rel="noopener noreferrer"
          >
            {t('wizard.aiEngine.browseRunners')}
            <ArrowUpRight className="size-4" />
          </a>
        </Button>
      </div>
    </div>
  );

  return (
    <div
      key={selected ? 'ai-engine-external-config' : 'ai-engine-external-picker'}
      className="mx-auto flex w-full max-w-4xl flex-col gap-6 animate-in fade-in-0 slide-in-from-right-4 duration-300 ease-out motion-reduce:animate-none lg:min-h-0 lg:flex-1"
    >
      <div className="shrink-0 text-center">
        <h2 className="text-xl font-semibold">
          {t('wizard.aiEngine.externalTitle')}
        </h2>
        <p className="mt-1 text-sm text-muted-foreground">
          {t('wizard.aiEngine.runnerDescription')}
        </p>
      </div>
      {(selected || allowExternal) && (
        <Button
          variant="ghost"
          size="sm"
          className="shrink-0 self-start"
          onClick={() => {
            if (selected) onSelect(null);
            else onChoiceChange('more-features');
          }}
        >
          <ArrowLeft className="size-4 mr-1.5" />
          {t(
            selected
              ? 'wizard.aiEngine.backToList'
              : 'wizard.aiEngine.backToChoices',
          )}
        </Button>
      )}
      {selected ? (
        <div className="flex min-h-0 flex-col gap-6 lg:flex-1 lg:flex-row">
          <div className="w-full shrink-0 lg:w-[300px] lg:overflow-y-auto lg:pr-2">
            {runnerCatalog}
          </div>
          <div className="min-w-0 flex-1 lg:overflow-y-auto lg:pr-2">
            {runnerConfigItems.length > 0 && (
              <Card
                key={selected}
                className="animate-in fade-in-0 slide-in-from-right-2 duration-300 motion-reduce:animate-none"
              >
                <CardHeader>
                  <CardTitle>
                    {t('wizard.config.aiConfig', { engine: runnerLabel })}
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  <DynamicFormComponent
                    itemConfigList={runnerConfigItems}
                    initialValues={runnerConfigValues as Record<string, object>}
                    onSubmit={stableRunnerConfigCb}
                    systemContext={{ is_wizard: true }}
                  />
                </CardContent>
              </Card>
            )}
          </div>
        </div>
      ) : (
        runnerCatalog
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Completion and test chat
// ---------------------------------------------------------------------------

function StepDone({
  endWizard,
  botUuid,
  pipelineUuid,
  scenarioId,
  scenario,
  applied,
  scenarioAnswers,
  preview,
  botName,
}: {
  endWizard: typeof leaveWizard;
  botUuid: string | null;
  pipelineUuid: string | null;
  scenarioId: string | null;
  scenario: OnboardingScenario | null;
  applied: OnboardingScenarioApplyResult | null;
  scenarioAnswers: WizardScenarioAnswers;
  /** What was applied, as last previewed; gone after a reload. */
  preview: OnboardingScenarioPreview | null;
  botName: string;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();

  const assistantReady = useAssistantReady();
  const [isCompleting, setIsCompleting] = useState(false);

  const botPage = botUuid
    ? `/home/bots?id=${encodeURIComponent(botUuid)}`
    : '/home/bots';

  const complete = useCallback(
    async (target: string, assistantRequest?: string) => {
      setIsCompleting(true);
      try {
        await endWizard('completed');
      } catch {
        toast.error(t('wizard.completeSaveError'));
        setIsCompleting(false);
        return;
      }
      if (assistantRequest) queueAssistantRequest(assistantRequest);
      setIsCompleting(false);
      navigate(target, {
        replace: true,
        state: assistantRequest
          ? { assistantHandoff: true }
          : target === '/home/bots'
            ? { onboardedBot: botUuid }
            : null,
      });
    },
    [navigate, botUuid, endWizard, t],
  );

  const handleBack = useCallback(() => void complete('/home/bots'), [complete]);
  const bot = scenario
    ? [botName, extractI18nObject(scenario.label)].join(' · ')
    : botName;
  const handleAskAssistant = () =>
    void complete(botPage, t('wizard.onboarding.refineRequest', { bot }));
  const handleDiagnose = () =>
    void complete(botPage, t('wizardUx.diagnoseRequest', { bot }));
  const handleUseTemplate = useCallback(
    (item: LibraryWorkflow) =>
      void complete(
        `/home/use-workflow?workflow=${encodeURIComponent(item.author)}/${encodeURIComponent(item.name)}`,
      ),
    [complete],
  );

  return (
    <div className="mx-auto max-w-lg space-y-4 text-center">
      <div className="space-y-5 rounded-2xl bg-card p-5 sm:p-8">
        <ScenarioArt id={scenarioId ?? 'custom'} className="w-36" />
        <div className="space-y-2">
          <h2 className="text-2xl font-semibold">{t('wizard.done.title')}</h2>
          <p className="text-sm text-balance text-muted-foreground">
            {scenario
              ? t('wizard.scenario.doneDescription', {
                  scenario: extractI18nObject(scenario.label),
                })
              : t('wizard.done.description')}
          </p>
        </div>
        <WizardTestChat
          pipelineUuid={pipelineUuid}
          scenarioId={scenarioId}
          busy={isCompleting}
          onDiagnose={assistantReady ? handleDiagnose : undefined}
        />
        <WizardNextSteps
          assistantReady={assistantReady}
          busy={isCompleting}
          onAskAssistant={handleAskAssistant}
          onUseTemplate={handleUseTemplate}
        />
      </div>
      {scenario && applied && (
        <details data-testid="wizard-done-summary" className="group text-left">
          <summary className="flex cursor-pointer list-none items-center gap-2 rounded-xl px-4 py-2 text-sm text-muted-foreground hover:text-foreground [&::-webkit-details-marker]:hidden">
            <Check className="size-4 shrink-0 text-(--lb-link)" />
            <span className="truncate">{bot}</span>
            <ChevronDown className="ml-auto size-4 shrink-0 group-open:rotate-180" />
          </summary>
          {preview ? (
            <BotProfileCard
              scenario={scenario}
              preview={preview}
              groups={scenarioAnswers.group_session_ids ?? []}
              knowledgeCount={scenarioAnswers.knowledge_base_uuids?.length ?? 0}
              botName={botName}
              artClassName="h-20"
            />
          ) : (
            <div className="rounded-(--lb-radius-card) bg-muted/60 p-4">
              <ScenarioSummaryList
                scenario={scenario}
                preview={{ summary: applied.summary }}
                groups={scenarioAnswers.group_session_ids ?? []}
                knowledgeCount={
                  scenarioAnswers.knowledge_base_uuids?.length ?? 0
                }
              />
            </div>
          )}
        </details>
      )}
      <Button
        variant="ghost"
        className="h-11"
        onClick={handleBack}
        disabled={isCompleting}
      >
        {isCompleting && <Loader2 className="size-4 animate-spin" />}
        {t('wizard.done.backToWorkbench')}
        <ArrowRight />
      </Button>
    </div>
  );
}
