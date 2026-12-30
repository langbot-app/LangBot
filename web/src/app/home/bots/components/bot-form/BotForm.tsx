import AdapterIcon from './AdapterIcon';
import ProactiveNotice from '@/app/home/components/proactive/ProactiveNotice';
import EntityLoadState from '@/components/EntityLoadState';
import { showBotError } from '../../bot-error';
import React, {
  forwardRef,
  useCallback,
  useEffect,
  useEffectEvent,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from 'react';
import i18n from 'i18next';
import { IChooseAdapterEntity } from '@/app/home/bots/components/bot-form/ChooseEntity';
import {
  DynamicFormItemConfig,
  getDefaultValues,
  parseDynamicFormItemType,
} from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import {
  DynamicFormItemType,
  IDynamicFormItemSchema,
} from '@/app/infra/entities/form/dynamic';
import { UUID } from 'uuidjs';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';
import { httpClient } from '@/app/infra/http/HttpClient';
import { systemInfo } from '@/app/infra/http';
import { useDraftReplies } from './use-draft-replies';
import ManualBotFlow from './ManualBotFlow';
import { useWorkspaceQuotaStatus } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import {
  Agent,
  Bot,
  EventBinding,
  MessagePolicy,
} from '@/app/infra/entities/api';
import { getAdapterDocUrl } from '@/app/infra/entities/adapter-docs';
import {
  Cable,
  TriangleAlert,
  ChevronDown,
  ChevronRight,
  Webhook,
  Route,
  Puzzle,
  Waypoints,
  ShieldCheck,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { MENU_CONFIG_KEY } from '@/app/home/bots/components/bot-menu/wxoa-menu-model';
import EventBindingsEditor, { type RouteDraft } from './EventBindingsEditor';
import { useLocation, useSearchParams } from 'react-router-dom';
import { singleChatId } from '../../chat-readiness';
import { BotSetupHelp } from './BotSetupHelp';
import EventRoutingHelp from './EventRoutingHelp';
import CommunityMaintainedBadge from './CommunityMaintainedBadge';
import PluginProcessorBindings from './PluginProcessorBindings';
import WorkflowListeners, { isListener } from './WorkflowListeners';
import RoutingLayer from './RoutingLayer';
import BotPluginsPanel from './BotPluginsPanel';
import BotMessagePolicyPanel from './BotMessagePolicyPanel';
import { BOT_SCOPE } from './PolicyScopeSelect';
import { savedBindings } from './route-order';
import { normalizeRouteOverride } from './message-policy';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Button } from '@/components/ui/button';

import { zodResolver } from '@hookform/resolvers/zod';
import { useForm, useWatch } from 'react-hook-form';
import { z } from 'zod';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';

import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { CustomApiError } from '@/app/infra/entities/common';
import { NEW_BOT_COMMAND_SETTINGS } from './command-processors';
import {
  groupByCategory,
  getCategoryLabel,
} from '@/app/infra/entities/adapter-categories';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import GuidedTour, {
  GuidedTourStep,
} from '@/app/home/components/guided-tour/GuidedTour';

type ConnectionMode = 'webhook' | 'persistent';

function supportsConnectionMode(
  config: IDynamicFormItemSchema[],
  mode: ConnectionMode,
) {
  const webhookField = config.find(
    (item) =>
      item.name === 'webhook_url' ||
      item.name === '__system.webhook_url' ||
      item.type === DynamicFormItemType.WEBHOOK_URL,
  );
  if (!webhookField) return mode === 'persistent';
  if (webhookField.show_if) return true;
  return mode === 'webhook';
}

function getSupportedConnectionModes(config: IDynamicFormItemSchema[]) {
  return (['webhook', 'persistent'] as const).filter((mode) =>
    supportsConnectionMode(config, mode),
  );
}

function conditionMatches(
  condition: NonNullable<IDynamicFormItemSchema['show_if']>,
  value: unknown,
) {
  if (condition.operator === 'eq') return value === condition.value;
  if (condition.operator === 'neq') return value !== condition.value;
  return Array.isArray(condition.value) && condition.value.includes(value);
}

function applyConnectionMode(
  config: IDynamicFormItemSchema[],
  values: Record<string, unknown>,
  mode: ConnectionMode,
) {
  const webhookField = config.find(
    (item) => item.type === DynamicFormItemType.WEBHOOK_URL,
  );
  const condition = webhookField?.show_if;
  if (!condition) return values;

  const controller = config.find((item) => item.name === condition.field);
  const candidates: unknown[] = [
    controller?.default,
    ...(controller?.options?.map((option) => option.name) ?? []),
    true,
    false,
    '',
  ];
  const shouldMatch = mode === 'webhook';
  const nextValue = candidates.find(
    (candidate) =>
      candidate !== undefined &&
      conditionMatches(condition, candidate) === shouldMatch,
  );
  if (nextValue === undefined) return values;
  return { ...values, [condition.field]: nextValue };
}

function detectConnectionMode(
  config: IDynamicFormItemSchema[],
  values: Record<string, unknown>,
): ConnectionMode {
  const webhookField = config.find(
    (item) => item.type === DynamicFormItemType.WEBHOOK_URL,
  );
  if (!webhookField) return 'persistent';
  if (!webhookField.show_if) return 'webhook';
  return conditionMatches(
    webhookField.show_if,
    values[webhookField.show_if.field] ??
      config.find((item) => item.name === webhookField.show_if?.field)?.default,
  )
    ? 'webhook'
    : 'persistent';
}

// Matches the VARCHAR(255) bots.name / bots.description columns.
const BOT_TEXT_MAX_LENGTH = 255;

const getFormSchema = (t: (key: string) => string) =>
  z.object({
    name: z
      .string()
      .min(1, { message: t('bots.botNameRequired') })
      .max(BOT_TEXT_MAX_LENGTH, { message: t('bots.botTextTooLong') }),
    description: z
      .string()
      .max(BOT_TEXT_MAX_LENGTH, { message: t('bots.botTextTooLong') })
      .optional(),
    adapter: z.string().min(1, { message: t('bots.adapterRequired') }),
    adapter_config: z.record(z.string(), z.any()),
    enable: z.boolean().optional(),
    plugin_processors: z
      .array(
        z.object({
          processor_uuid: z.string(),
          enabled: z.boolean(),
          kind: z.literal('workflow').optional(),
        }),
      )
      .optional(),
    command_settings: z
      .object({
        enabled: z.boolean(),
        prefixes: z.array(z.string()),
        group_bypass_respond_rules: z.boolean().optional(),
        platform_commands: z
          .object({ enabled: z.boolean(), selected: z.array(z.string()) })
          .optional(),
        processors: z.array(
          z.object({
            processor_uuid: z.string(),
            enabled: z.boolean(),
          }),
        ),
      })
      .optional(),
    message_policy: z.any().optional(),
    event_bindings: z
      .array(
        z.object({
          id: z.string().optional(),
          event_pattern: z.string(),
          target_type: z.enum([
            'agent',
            'pipeline',
            'event_processor',
            'workflow',
            'discard',
          ]),
          target_uuid: z.string(),
          filters: z.array(z.record(z.string(), z.any())).optional(),
          priority: z.number(),
          enabled: z.boolean(),
          description: z.string().optional(),
          order: z.number().optional(),
          policy: z.any().optional(),
        }),
      )
      .optional(),
  });

// Adapter config keys edited outside the dynamic form (e.g. the WeChat
// Official Account menu tab). The dynamic form only emits declared fields, so
// keep these when it reports changes.
const EDITOR_MANAGED_CONFIG_KEYS = [MENU_CONFIG_KEY];

function preserveEditorManagedConfig(
  current: Record<string, unknown> | undefined,
  values: Record<string, unknown>,
): Record<string, unknown> {
  const next = { ...values };
  for (const key of EDITOR_MANAGED_CONFIG_KEYS) {
    if (current && key in current && !(key in next)) next[key] = current[key];
  }
  return next;
}

export interface BotFormHandle {
  advanceRevision: (previous?: string, next?: string) => void;
  syncBasicInfo: (values: { name: string; description: string }) => void;
}

export type BotFormValues = z.infer<ReturnType<typeof getFormSchema>>;

interface BotFormProps {
  initBotId?: string;
  enabled?: boolean;
  onFormSubmit: (value: BotFormValues) => void;
  onNewBotCreated: (botId: string) => void;
  onDirtyChange?: (dirty: { platform: boolean; advanced: boolean }) => void;
  onAdapterLabelChange?: (label: string) => void;
  guideEnabled?: boolean;
  active?: boolean;
  onRouteChange?: (changed: boolean) => void;
  advanced?: boolean;
  replyDirty?: boolean;
}

const BotForm = forwardRef<BotFormHandle, BotFormProps>(function BotForm(
  {
    initBotId,
    enabled,
    onFormSubmit,
    onNewBotCreated,
    onDirtyChange,
    onAdapterLabelChange,
    guideEnabled = true,
    active = true,
    onRouteChange,
    advanced = false,
    replyDirty,
  },
  ref,
) {
  const { t } = useTranslation();
  const { refreshPipelines } = useSidebarData();
  const replies = useDraftReplies(!initBotId);
  const { bots: botQuota } = useWorkspaceQuotaStatus();
  const formSchema = getFormSchema(t);

  const form = useForm<z.infer<typeof formSchema>>({
    resolver: zodResolver(formSchema),
    defaultValues: {
      name: '',
      description: '',
      adapter: '',
      adapter_config: {},
      enable: true,
      event_bindings: [],
      plugin_processors: [],
      command_settings: NEW_BOT_COMMAND_SETTINGS,
    },
  });

  // Track whether initial data loading is complete.
  // setValue calls during init should NOT mark the form as dirty.
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [initialDataLoaded, setInitialDataLoaded] = useState(false);
  const revision = useRef<string | undefined>(undefined);
  const isInitializing = useRef(true);

  const [adapterNameToDynamicConfigMap, setAdapterNameToDynamicConfigMap] =
    useState(new Map<string, IDynamicFormItemSchema[]>());
  const [showDynamicForm, setShowDynamicForm] = useState<boolean>(false);
  const [adapterNameList, setAdapterNameList] = useState<
    IChooseAdapterEntity[]
  >([]);
  const [adapterDescriptionList, setAdapterDescriptionList] = useState<
    Record<string, string>
  >({});
  const [adapterHelpLinks, setAdapterHelpLinks] = useState<
    Record<string, Record<string, string>>
  >({});
  const [adapterSupportedEvents, setAdapterSupportedEvents] = useState<
    Record<string, string[]>
  >({});

  const [agentNameList, setAgentNameList] = useState<Agent[]>([]);
  const [policyScope, setPolicyScope] = useState(BOT_SCOPE);

  // `routeChat=group:<id>` (from Sessions or an execution trace) asks the
  // routing editor to pre-create a rule for that chat once the bot is loaded.
  const [searchParams, setSearchParams] = useSearchParams();
  // A contextual question already gives the user the next step.
  const { state } = useLocation();
  const assistantHandoff = state?.assistantHandoff;
  // `section=routes|plugins|policy` opens a routing page (upgrade checks).
  const requestedSection = searchParams.get('section');
  const [routingTab, setRoutingTab] = useState(
    ['routes', 'plugins', 'policy'].includes(requestedSection ?? '')
      ? requestedSection!
      : 'routes',
  );
  useEffect(() => {
    if (['routes', 'plugins', 'policy'].includes(requestedSection ?? ''))
      setRoutingTab(requestedSection!);
  }, [requestedSection]);
  const routeChat = searchParams.get('routeChat');
  const routeTarget = searchParams.get('routeTarget');
  const routeDraft = useMemo<RouteDraft | null>(() => {
    const match = /^(group|person):(.+)$/.exec(routeChat ?? '');
    return match
      ? {
          chatType: match[1] as RouteDraft['chatType'],
          chatId: match[2],
          targetUuid: routeTarget ?? undefined,
        }
      : null;
  }, [routeChat, routeTarget]);
  const clearRouteDraft = useCallback(
    () =>
      setSearchParams(
        (previous) => {
          const next = new URLSearchParams(previous);
          next.delete('routeChat');
          next.delete('routeTarget');
          next.set('section', 'routes');
          return next;
        },
        { replace: true },
      ),
    [setSearchParams],
  );

  const [dynamicFormConfigList, setDynamicFormConfigList] = useState<
    IDynamicFormItemSchema[]
  >([]);
  const [isLoading, setIsLoading] = useState<boolean>(false);
  const [webhookUrl, setWebhookUrl] = useState<string>('');
  const [extraWebhookUrl, setExtraWebhookUrl] = useState<string>('');
  const [connectionMode, setConnectionMode] = useState<ConnectionMode | null>(
    null,
  );

  // Watch adapter and adapter_config for filtering
  const currentAdapter = form.watch('adapter');
  const manualReview =
    !initBotId && !!currentAdapter && state?.manualReview === true;
  const adapterLabel =
    adapterNameList.find((adapter) => adapter.value === currentAdapter)
      ?.label ??
    currentAdapter ??
    '';
  useEffect(() => {
    onAdapterLabelChange?.(adapterLabel);
  }, [adapterLabel, onAdapterLabelChange]);
  const currentAdapterConfig = form.getValues('adapter_config');
  const embedTitle = useWatch({
    control: form.control,
    name: 'adapter_config',
    compute: (config) => config?.title,
  });
  const dynamicFormSystemContext = useMemo(
    () => ({
      bot_uuid: initBotId,
      webhook_url: webhookUrl,
      onebot_ws_url: webhookUrl
        ? webhookUrl.replace(/^http/, 'ws').replace(/\/$/, '') +
          '/onebot/v11/ws'
        : '',
      extra_webhook_url: extraWebhookUrl,
      adapter_config: { title: embedTitle },
      outbound_ips: systemInfo.outbound_ips,
    }),
    [initBotId, webhookUrl, extraWebhookUrl, embedTitle],
  );

  // Group adapters by category for the Select dropdown. Legacy adapters are
  // split out and shown in a collapsed group at the bottom so they're
  // de-emphasized but still usable for existing configurations.
  const activeAdapters = useMemo(
    () => adapterNameList.filter((a) => !a.legacy),
    [adapterNameList],
  );
  const legacyAdapters = useMemo(
    () => adapterNameList.filter((a) => a.legacy),
    [adapterNameList],
  );
  const groupedAdapters = useMemo(
    () => groupByCategory(activeAdapters),
    [activeAdapters],
  );
  const [commandCapabilities, setCommandCapabilities] = useState<
    Record<
      string,
      import('@/app/infra/entities/api').PlatformCommandCapability | undefined
    >
  >({});
  // Whether the collapsed legacy adapter group is expanded in the Select.
  const [showLegacyAdapters, setShowLegacyAdapters] = useState(false);

  // Auto-expand the legacy group when the selected adapter is itself legacy,
  // so editing an existing bot on a legacy adapter still reveals the choice.
  useEffect(() => {
    if (
      currentAdapter &&
      legacyAdapters.some((a) => a.value === currentAdapter)
    ) {
      setShowLegacyAdapters(true);
    }
  }, [currentAdapter, legacyAdapters]);

  // Notify parent when dirty state changes
  const { dirtyFields } = form.formState;
  const platformDirty = !!(dirtyFields.adapter || dirtyFields.adapter_config);
  const routingDirty = !!(
    dirtyFields.event_bindings ||
    dirtyFields.command_settings ||
    dirtyFields.plugin_processors ||
    dirtyFields.message_policy
  );
  useEffect(() => {
    onDirtyChange?.({ platform: platformDirty, advanced: routingDirty });
  }, [platformDirty, routingDirty, onDirtyChange]);

  useImperativeHandle(ref, () => ({
    advanceRevision(previous, next) {
      if (revision.current === previous && next) revision.current = next;
    },
    syncBasicInfo(values) {
      form.reset(
        {
          ...form.getValues(),
          name: values.name,
          description: values.description,
        },
        { keepDirtyValues: true },
      );
    },
  }));

  const loadForm = useEffectEvent(async (signal: AbortSignal) => {
    setInitialDataLoaded(false);
    setLoadFailed(false);
    isInitializing.current = true;
    try {
      await initBotFormComponent(signal);
      if (signal.aborted) return;
      if (!initBotId) {
        form.reset();
        setWebhookUrl('');
        setExtraWebhookUrl('');
        return;
      }

      const { bot } = await httpClient.getBot(initBotId);
      if (signal.aborted) return;
      revision.current = bot.config_revision;
      // Reset the dirty baseline before applying a route draft from a deep link.
      form.reset({
        name: bot.name,
        description: bot.description,
        adapter: bot.adapter,
        adapter_config: bot.adapter_config,
        enable: bot.enable ?? true,
        event_bindings: savedBindings(bot.event_bindings ?? []),
        message_policy: bot.message_policy,
        plugin_processors: bot.plugin_processors ?? [],
        command_settings: bot.command_settings ?? {
          enabled: true,
          prefixes: ['/'],
          processors: [],
        },
      });
      handleAdapterSelect(bot.adapter, true);
      const runtime = bot.adapter_runtime_values as
        | { webhook_full_url?: string; extra_webhook_full_url?: string }
        | undefined;
      setWebhookUrl(runtime?.webhook_full_url ?? '');
      setExtraWebhookUrl(runtime?.extra_webhook_full_url ?? '');
    } catch (err) {
      if (signal.aborted) return;
      setLoadFailed(true);
      toast.error(
        t('bots.getBotConfigError') + ((err as CustomApiError)?.msg ?? ''),
      );
    } finally {
      if (!signal.aborted) {
        isInitializing.current = false;
        setInitialDataLoaded(true);
      }
    }
  });

  useEffect(() => {
    // A late response from an earlier load must not overwrite edits or a route draft.
    const controller = new AbortController();
    void loadForm(controller.signal);
    return () => controller.abort();
    // This project’s hook linter predates stable useEffectEvent. Reload only on ID or retry.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initBotId, loadAttempt]);

  async function initBotFormComponent(signal: AbortSignal) {
    // Only existing bots need processor and workflow choices for routing.
    if (initBotId) {
      const [agentsRes, workflowsRes] = await Promise.all([
        httpClient.getAgents(),
        httpClient.getWorkflows().catch(() => ({ workflows: [] })),
      ]);
      if (signal.aborted) return;
      // Workflows are listed with the other processors so route cards can name them.
      setAgentNameList([
        ...agentsRes.agents,
        ...workflowsRes.workflows.map((workflow) => ({
          uuid: workflow.uuid,
          name: workflow.name,
          description: workflow.description ?? '',
          emoji: workflow.emoji ?? undefined,
          kind: 'workflow' as const,
        })),
      ]);
    }
    const adaptersRes = await httpClient.getAdapters();
    if (signal.aborted) return;
    setCommandCapabilities(
      Object.fromEntries(
        adaptersRes.adapters.map((item) => [
          item.name,
          item.spec.command_registration,
        ]),
      ),
    );
    setAdapterNameList(
      adaptersRes.adapters.map((item) => {
        return {
          label: extractI18nObject(item.label),
          value: item.name,
          categories: item.spec.categories,
          legacy: item.spec.legacy,
          communityMaintained: item.spec.community_maintained,
        };
      }),
    );

    setAdapterDescriptionList(
      adaptersRes.adapters.reduce(
        (acc, item) => {
          acc[item.name] = extractI18nObject(item.description);
          return acc;
        },
        {} as Record<string, string>,
      ),
    );

    setAdapterHelpLinks(
      adaptersRes.adapters.reduce(
        (acc, item) => {
          if (item.spec.help_links) {
            acc[item.name] = item.spec.help_links;
          }
          return acc;
        },
        {} as Record<string, Record<string, string>>,
      ),
    );

    setAdapterSupportedEvents(
      adaptersRes.adapters.reduce(
        (acc, item) => {
          acc[item.name] = item.spec.supported_events || [];
          return acc;
        },
        {} as Record<string, string[]>,
      ),
    );

    adaptersRes.adapters.forEach((rawAdapter) => {
      adapterNameToDynamicConfigMap.set(
        rawAdapter.name,
        rawAdapter.spec.config.map(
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
        ),
      );
    });
    setAdapterNameToDynamicConfigMap(adapterNameToDynamicConfigMap);
  }

  function handleAdapterSelect(adapterName: string, preserveConfig = false) {
    if (adapterName) {
      const adapterConfig = adapterNameToDynamicConfigMap.get(adapterName);
      if (adapterConfig) {
        setDynamicFormConfigList(adapterConfig);
        if (!preserveConfig) {
          const defaultValues = getDefaultValues(adapterConfig);
          const supportedModes = getSupportedConnectionModes(adapterConfig);
          const nextMode =
            supportedModes.length === 1 ? supportedModes[0] : null;
          setConnectionMode(nextMode);
          form.setValue(
            'adapter_config',
            nextMode
              ? applyConnectionMode(adapterConfig, defaultValues, nextMode)
              : defaultValues,
          );
        } else {
          setConnectionMode(
            detectConnectionMode(
              adapterConfig,
              form.getValues('adapter_config') || {},
            ),
          );
        }
      }
      setShowDynamicForm(true);
    } else {
      setConnectionMode(null);
      setShowDynamicForm(false);
    }
  }

  function selectAdapter(adapterName: string) {
    // Keep an automatic name in sync until the user customizes it.
    const name = form.getValues('name')?.trim();
    if (!name || (!initBotId && name === adapterLabel)) {
      const selectedAdapter = adapterNameList.find(
        (adapter) => adapter.value === adapterName,
      );
      if (selectedAdapter) {
        form.setValue('name', selectedAdapter.label, {
          shouldDirty: true,
          shouldValidate: true,
        });
      }
    }
    form.setValue('adapter', adapterName, {
      shouldDirty: !isInitializing.current,
      shouldValidate: true,
    });
    handleAdapterSelect(adapterName, false);
  }

  function handleConnectionModeChange(mode: ConnectionMode) {
    if (!currentAdapter) return;
    const adapterConfig =
      adapterNameToDynamicConfigMap.get(currentAdapter) ?? [];
    if (!supportsConnectionMode(adapterConfig, mode)) return;
    setConnectionMode(mode);
    form.setValue(
      'adapter_config',
      applyConnectionMode(adapterConfig, currentAdapterConfig, mode),
      { shouldDirty: true },
    );
  }

  const supportedConnectionModes = useMemo(
    () =>
      currentAdapter
        ? getSupportedConnectionModes(
            adapterNameToDynamicConfigMap.get(currentAdapter) ?? [],
          )
        : [],
    [adapterNameToDynamicConfigMap, currentAdapter],
  );

  const connectionModeControllerNames = useMemo(() => {
    if (supportedConnectionModes.length <= 1) return [];
    const webhookField = dynamicFormConfigList.find(
      (item) => item.type === DynamicFormItemType.WEBHOOK_URL,
    );
    return webhookField?.show_if?.field ? [webhookField.show_if.field] : [];
  }, [dynamicFormConfigList, supportedConnectionModes.length]);

  const botGuideSteps = useMemo<GuidedTourStep[]>(() => {
    const steps: GuidedTourStep[] = [];

    if (supportedConnectionModes.length > 1) {
      steps.push({
        id: 'connection',
        target: '[data-guide="bot-connection-mode"]',
        title: t('guidedTour.bot.connection.title'),
        description: t('guidedTour.bot.connection.description'),
      });
    }

    if (dynamicFormConfigList.length > 0) {
      const docsUrl = getAdapterDocUrl(
        currentAdapter ? adapterHelpLinks[currentAdapter] : undefined,
        i18n.language,
      );
      steps.push({
        id: 'parameters',
        target: '[data-guide="bot-adapter-parameters"]',
        title: t('guidedTour.bot.parameters.title'),
        description: t('guidedTour.bot.parameters.description'),
        action: docsUrl
          ? {
              href: docsUrl,
              label: t('guidedTour.bot.parameters.action'),
            }
          : undefined,
      });
    }

    steps.push({
      id: 'save',
      target: '[data-guide="bot-config-save"]',
      title: t('guidedTour.bot.save.title'),
      description: t('guidedTour.bot.save.description'),
    });
    return steps;
  }, [
    adapterHelpLinks,
    currentAdapter,
    dynamicFormConfigList,
    supportedConnectionModes.length,
    t,
  ]);

  async function createDraft() {
    if (!manualReview || !guideEnabled || botQuota.disabled || replies.blocked)
      return;
    setIsLoading(true);
    const newBot: Bot = {
      name: form.getValues('name'),
      description: form.getValues('description') ?? '',
      adapter: currentAdapter,
      adapter_config: form.getValues('adapter_config') || {},
      enable: false,
      event_bindings: [],
      plugin_processors: [],
      command_settings:
        form.getValues('command_settings') || NEW_BOT_COMMAND_SETTINGS,
    };

    try {
      newBot.event_bindings = await replies.bindingsForDraft(newBot.name);
      const res = await httpClient.createBot(newBot);
      void refreshPipelines();
      toast.success(t('bots.createSuccess'));
      onNewBotCreated(res.uuid);
    } catch (error) {
      const err = error as CustomApiError & {
        code?: string;
        data?: { uuid?: string };
      };
      showBotError(err, t('bots.createError'), t);
      if (err.code === 'bot_apply_failed' && err.data?.uuid) {
        onNewBotCreated(err.data.uuid);
        return;
      }
    } finally {
      setIsLoading(false);
    }
  }

  function onDynamicFormSubmit() {
    if (isLoading || !active || (advanced && routeChanged && replyDirty))
      return;
    if (!initBotId) {
      void createDraft();
      return;
    }
    if (advanced ? !routingDirty : !platformDirty) return;
    setIsLoading(true);
    // Save only the visible editor. A routing change must not publish a
    // connection draft, and connecting must not commit unfinished routing.
    const values = form.getValues();
    const updateBot: Partial<Bot> = advanced
      ? {
          enable: !!enabled,
          event_bindings: (values.event_bindings ?? []).map((binding) =>
            binding.target_type === 'discard'
              ? binding
              : { ...binding, policy: normalizeRouteOverride(binding.policy) },
          ),
          plugin_processors: values.plugin_processors ?? [],
          command_settings: values.command_settings,
          ...(values.message_policy
            ? { message_policy: values.message_policy }
            : {}),
        }
      : {
          adapter: values.adapter,
          adapter_config: values.adapter_config,
          enable: true,
        };
    httpClient
      .updateBot(initBotId, updateBot, revision.current)
      .then((result) => {
        revision.current = result?.revision ?? revision.current;
        // Rebase the saved section and keep unsaved sibling values dirty.
        const previous = form.formState.defaultValues as BotFormValues;
        form.reset({ ...previous, ...updateBot } as BotFormValues);
        function retain<K extends keyof BotFormValues>(key: K) {
          form.setValue(key, values[key], { shouldDirty: true });
        }
        if (advanced && platformDirty) {
          retain('adapter');
          retain('adapter_config');
        } else if (!advanced && routingDirty) {
          retain('event_bindings');
          retain('message_policy');
          retain('plugin_processors');
          retain('command_settings');
        }
        onFormSubmit(form.getValues());
        toast.success(t('bots.saveSuccess'));
      })
      .catch((err) => {
        if ((err as { code?: string })?.code === 'config_conflict')
          toast.error(t('plugins.configConflict'));
        else showBotError(err, t('bots.saveError'), t);
      })
      .finally(() => {
        setIsLoading(false);
      });
  }

  const hasProcessing =
    (form.watch('event_bindings') ?? []).some(
      (binding) =>
        binding.enabled !== false &&
        !!binding.event_pattern &&
        (binding.target_type === 'discard' ||
          agentNameList.some((agent) => agent.uuid === binding.target_uuid)),
    ) ||
    (form.watch('plugin_processors') ?? []).some(
      (processor) => processor.enabled !== false && !!processor.processor_uuid,
    );

  const routeCount = (form.watch('event_bindings') ?? []).length;
  const watchedBindings = (form.watch('event_bindings') ??
    []) as EventBinding[];
  const chatId = singleChatId(watchedBindings);
  const savedChatId = singleChatId(
    form.formState.defaultValues?.event_bindings as EventBinding[] | undefined,
  );
  const routeChanged =
    !!initBotId && initialDataLoaded && chatId !== savedChatId;
  useEffect(() => {
    onRouteChange?.(routeChanged);
  }, [onRouteChange, routeChanged]);
  const docs = getAdapterDocUrl(
    adapterHelpLinks[currentAdapter],
    i18n.language,
  );
  const watchedPolicy = form.watch('message_policy') as
    MessagePolicy | undefined;
  const setBindings = (bindings: EventBinding[]) =>
    form.setValue('event_bindings', bindings, { shouldDirty: true });
  const setBotPolicy = (policy: MessagePolicy) =>
    form.setValue('message_policy', policy, { shouldDirty: true });
  const subscriptions = form.watch('plugin_processors') ?? [];
  const listenerCount = subscriptions.filter(isListener).length;
  const pluginProcessorCount = subscriptions.length - listenerCount;

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!initialDataLoaded) return <EntityLoadState />;

  return (
    <Form {...form}>
      <form
        id="bot-form"
        onSubmit={(event) => {
          // A nested dialog portal must never submit and enable the bot.
          if (event.target === event.currentTarget)
            void form.handleSubmit(onDynamicFormSubmit)(event);
        }}
        aria-busy={isLoading}
        className={cn('w-full min-w-0 max-w-full', initBotId && 'lg:h-full')}
      >
        <fieldset
          className={cn(
            'w-full min-w-0 max-w-full',
            initBotId && 'mx-auto lg:h-full lg:min-h-0',
            initBotId && (advanced ? 'max-w-5xl' : 'max-w-3xl'),
          )}
          disabled={isLoading || !active}
        >
          {!initBotId ? (
            <ManualBotFlow
              adapters={adapterNameList}
              adapterDescriptionList={adapterDescriptionList}
              onSelect={selectAdapter}
              review={manualReview}
              docs={docs}
              quota={botQuota}
              replies={replies}
            />
          ) : (
            !advanced && (
              <Card
                className="min-w-0 lg:max-h-full lg:overflow-hidden"
                data-testid="bot-platform"
              >
                <CardHeader>
                  <CardTitle className="flex items-center gap-2">
                    <Cable
                      className="size-5 shrink-0 text-[var(--lb-link)]"
                      aria-hidden
                    />
                    {t('bots.adapterConfig')}
                  </CardTitle>
                  {guideEnabled && (
                    <CardDescription className="mt-1 leading-6">
                      {enabled
                        ? t('botUx.test', {
                            sessions: t('bots.sessionMonitor.title'),
                            platform:
                              adapterLabel ||
                              t('bots.adapterEventCurrentPlatform'),
                          })
                        : t('botUx.connect')}
                    </CardDescription>
                  )}
                </CardHeader>
                <CardContent
                  className={cn(
                    'min-w-0 space-y-4',
                    initBotId && 'lg:min-h-0 lg:flex-1 lg:overflow-y-auto',
                  )}
                >
                  <div data-guide="bot-adapter">
                    <FormField
                      control={form.control}
                      name="adapter"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel className="sr-only">
                            {t('bots.platformAdapter')}
                            <span className="text-destructive">*</span>
                          </FormLabel>
                          <FormControl>
                            <div className="flex flex-wrap items-center gap-2">
                              <Select
                                onValueChange={(value) => {
                                  selectAdapter(value);
                                }}
                                value={field.value}
                              >
                                <SelectTrigger
                                  aria-label={t('bots.platformAdapter')}
                                  className="w-full min-w-0 overflow-hidden"
                                >
                                  {field.value ? (
                                    <div className="flex min-w-0 items-center gap-2">
                                      <AdapterIcon
                                        name={field.value}
                                        className="h-5 w-5 shrink-0 rounded"
                                      />
                                      {(() => {
                                        const selectedAdapter =
                                          adapterNameList.find(
                                            (a) => a.value === field.value,
                                          );

                                        return (
                                          <>
                                            <span className="min-w-0 truncate">
                                              {selectedAdapter?.label ??
                                                field.value}
                                            </span>
                                            {selectedAdapter?.legacy && (
                                              <span className="shrink-0 rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-300">
                                                {t('bots.legacyAdapterBadge')}
                                              </span>
                                            )}
                                            {selectedAdapter?.communityMaintained && (
                                              <CommunityMaintainedBadge />
                                            )}
                                          </>
                                        );
                                      })()}
                                    </div>
                                  ) : (
                                    <SelectValue
                                      placeholder={t('bots.selectAdapter')}
                                    />
                                  )}
                                </SelectTrigger>
                                <SelectContent className="z-[70]">
                                  {groupedAdapters.map((group) => (
                                    <SelectGroup
                                      key={group.categoryId ?? 'uncategorized'}
                                    >
                                      {group.categoryId && (
                                        <SelectLabel>
                                          {getCategoryLabel(
                                            t,
                                            group.categoryId,
                                          )}
                                        </SelectLabel>
                                      )}
                                      {group.items.map((item) => (
                                        <SelectItem
                                          key={`${group.categoryId ?? 'uncategorized'}:${item.value}`}
                                          value={item.value}
                                        >
                                          <div className="flex min-w-0 w-full items-center gap-2">
                                            <AdapterIcon
                                              name={item.value}
                                              className="h-5 w-5 shrink-0 rounded"
                                            />
                                            <span className="min-w-0 truncate">
                                              {item.label}
                                            </span>
                                            {item.communityMaintained && (
                                              <CommunityMaintainedBadge className="ml-auto" />
                                            )}
                                          </div>
                                        </SelectItem>
                                      ))}
                                    </SelectGroup>
                                  ))}
                                  {legacyAdapters.length > 0 && (
                                    <>
                                      <div
                                        role="button"
                                        tabIndex={0}
                                        onClick={(e) => {
                                          e.preventDefault();
                                          e.stopPropagation();
                                          setShowLegacyAdapters((v) => !v);
                                        }}
                                        onKeyDown={(e) => {
                                          if (
                                            e.key === 'Enter' ||
                                            e.key === ' '
                                          ) {
                                            e.preventDefault();
                                            setShowLegacyAdapters((v) => !v);
                                          }
                                        }}
                                        className="flex cursor-pointer items-center gap-1 px-2 py-1.5 text-xs font-medium text-muted-foreground hover:text-foreground border-t mt-1 pt-2"
                                      >
                                        {showLegacyAdapters ? (
                                          <ChevronDown className="h-3.5 w-3.5" />
                                        ) : (
                                          <ChevronRight className="h-3.5 w-3.5" />
                                        )}
                                        {t('bots.legacyAdapters')}
                                        <span className="ml-1 rounded bg-muted px-1.5 py-0.5 text-[10px]">
                                          {legacyAdapters.length}
                                        </span>
                                      </div>
                                      {showLegacyAdapters && (
                                        <>
                                          <p className="whitespace-pre-line px-2 pb-1 text-[11px] leading-snug text-muted-foreground">
                                            {t('bots.legacyAdaptersHint')}
                                          </p>
                                          <SelectGroup>
                                            {legacyAdapters.map((item) => (
                                              <SelectItem
                                                key={`legacy:${item.value}`}
                                                value={item.value}
                                              >
                                                <div className="flex min-w-0 w-full items-center gap-2 opacity-70">
                                                  <AdapterIcon
                                                    name={item.value}
                                                    className="h-5 w-5 shrink-0 rounded grayscale"
                                                  />
                                                  <span className="min-w-0 truncate">
                                                    {item.label}
                                                  </span>
                                                  <span className="ml-auto shrink-0 rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-300">
                                                    {t(
                                                      'bots.legacyAdapterBadge',
                                                    )}
                                                  </span>
                                                  {item.communityMaintained && (
                                                    <CommunityMaintainedBadge />
                                                  )}
                                                </div>
                                              </SelectItem>
                                            ))}
                                          </SelectGroup>
                                        </>
                                      )}
                                    </>
                                  )}
                                </SelectContent>
                              </Select>
                            </div>
                          </FormControl>
                          <BotSetupHelp
                            platform={adapterLabel}
                            enabled={enabled}
                            docs={docs}
                          />
                          <ProactiveNotice adapter={currentAdapter} />
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>

                  {currentAdapter && supportedConnectionModes.length > 1 && (
                    <div data-guide="bot-connection-mode" className="space-y-3">
                      <h3 className="text-sm font-medium">
                        {t('bots.connectionMode')}
                      </h3>
                      <ToggleGroup
                        type="single"
                        value={connectionMode ?? ''}
                        onValueChange={(value) => {
                          if (value) {
                            handleConnectionModeChange(value as ConnectionMode);
                          }
                        }}
                        variant="outline"
                        className="grid w-full grid-cols-[repeat(auto-fit,minmax(min(100%,9rem),1fr))] gap-2"
                        spacing={3}
                      >
                        <ToggleGroupItem
                          value="webhook"
                          disabled={
                            !supportedConnectionModes.includes('webhook')
                          }
                          className="h-auto min-h-16 justify-start gap-2 whitespace-normal px-3 py-2 text-left data-[state=on]:border-[var(--lb-active-border)] data-[state=on]:bg-[var(--lb-selection)]"
                        >
                          <Webhook className="size-5 shrink-0 text-primary" />
                          <span>
                            <span className="block font-medium">
                              {t('bots.connectionWebhook')}
                            </span>
                            <span className="mt-1 block text-xs font-normal text-muted-foreground">
                              {t('bots.connectionWebhookDescription')}
                            </span>
                          </span>
                        </ToggleGroupItem>
                        <ToggleGroupItem
                          value="persistent"
                          disabled={
                            !supportedConnectionModes.includes('persistent')
                          }
                          className="h-auto min-h-16 justify-start gap-2 whitespace-normal px-3 py-2 text-left data-[state=on]:border-[var(--lb-active-border)] data-[state=on]:bg-[var(--lb-selection)]"
                        >
                          <Cable className="size-5 shrink-0 text-primary" />
                          <span>
                            <span className="block font-medium">
                              {t('bots.connectionPersistent')}
                            </span>
                            <span className="mt-1 block text-xs font-normal text-muted-foreground">
                              {t('bots.connectionPersistentDescription')}
                            </span>
                          </span>
                        </ToggleGroupItem>
                      </ToggleGroup>
                    </div>
                  )}

                  {showDynamicForm && dynamicFormConfigList.length > 0 && (
                    <div data-guide="bot-adapter-parameters">
                      <DynamicFormComponent
                        itemConfigList={dynamicFormConfigList}
                        hiddenItemNames={connectionModeControllerNames}
                        emitInitialValues={false}
                        initialValues={currentAdapterConfig}
                        onSubmit={(values) => {
                          form.setValue(
                            'adapter_config',
                            preserveEditorManagedConfig(
                              form.getValues('adapter_config'),
                              values as Record<string, unknown>,
                            ),
                            { shouldDirty: !isInitializing.current },
                          );
                        }}
                        systemContext={dynamicFormSystemContext}
                      />
                    </div>
                  )}
                </CardContent>
              </Card>
            )
          )}

          {initBotId && advanced && currentAdapter && (
            <Card
              data-guide="bot-routing"
              className={cn(
                'min-w-0',
                !hasProcessing && 'pt-0',
                'lg:max-h-full lg:overflow-hidden',
              )}
            >
              {!hasProcessing && (
                <div
                  role="status"
                  className="flex shrink-0 items-start gap-2.5 rounded-t-xl border-b border-amber-200 bg-amber-50 px-6 py-3 text-sm leading-relaxed text-amber-800 dark:border-amber-800/50 dark:bg-amber-950/40 dark:text-amber-200"
                >
                  <TriangleAlert
                    className="mt-0.5 size-4 shrink-0"
                    aria-hidden="true"
                  />
                  <p>{t('botSetup.warning')}</p>
                </div>
              )}
              <CardHeader className="flex flex-wrap items-center justify-between gap-x-4 gap-y-3">
                <CardTitle className="flex items-center gap-2">
                  <Route
                    className="size-5 shrink-0 text-[var(--lb-link)]"
                    aria-hidden
                  />
                  {t('bots.eventRouting')}
                  <EventRoutingHelp />
                </CardTitle>
              </CardHeader>
              <CardContent
                className={cn(
                  'min-w-0',
                  initBotId && 'lg:min-h-0 lg:flex-1 lg:overflow-y-auto',
                )}
              >
                <Tabs
                  value={routingTab}
                  onValueChange={setRoutingTab}
                  className="@container/routing min-w-0 gap-4"
                >
                  <TabsList className="grid h-auto min-h-10 w-full grid-cols-[0.8fr_1.2fr_1fr] items-stretch @lg/routing:flex @lg/routing:w-fit @lg/routing:max-w-full [&>[role=tab]]:min-h-9 [&>[role=tab]]:flex-initial [&>[role=tab]]:whitespace-normal [&>[role=tab]]:wrap-anywhere [&>[role=tab]]:px-1 [&>[role=tab]]:text-xs @lg/routing:[&>[role=tab]]:px-3 @lg/routing:[&>[role=tab]]:text-sm">
                    <TabsTrigger value="routes" className="gap-1.5">
                      <Route className="size-4 @max-lg/routing:hidden" />
                      {t('bots.routingTabs.routes')}
                      {routeCount > 0 && (
                        <span className="rounded-full @max-lg/routing:hidden bg-muted-foreground/15 px-1.5 text-[11px] leading-4 tabular-nums">
                          {routeCount}
                        </span>
                      )}
                    </TabsTrigger>
                    <TabsTrigger value="plugins" className="gap-1.5">
                      <Puzzle className="size-4 @max-lg/routing:hidden" />
                      {t('bots.routingTabs.plugins')}
                    </TabsTrigger>
                    <TabsTrigger value="policy" className="gap-1.5">
                      <ShieldCheck className="size-4 @max-lg/routing:hidden" />
                      {t('bots.routingTabs.policy')}
                    </TabsTrigger>
                  </TabsList>
                  <TabsContent value="routes" className="min-w-0">
                    <EventBindingsEditor
                      form={form}
                      onAgentCreated={(agent) =>
                        setAgentNameList((items) => [
                          ...items.filter((item) => item.uuid !== agent.uuid),
                          agent,
                        ])
                      }
                      botId={initBotId}
                      selectedRuleId={
                        active && !routeDraft
                          ? searchParams.get('ruleId')
                          : null
                      }
                      routeDraft={initBotId ? routeDraft : null}
                      onRouteDraftApplied={clearRouteDraft}
                      supportedEvents={
                        adapterSupportedEvents[currentAdapter] || []
                      }
                      agentOptions={agentNameList.filter(
                        (agent) =>
                          agent.kind !== 'event_processor' &&
                          agent.kind !== 'command_processor',
                      )}
                    />
                  </TabsContent>
                  <TabsContent value="plugins" className="min-w-0">
                    <p className="mb-3 text-xs leading-relaxed text-muted-foreground">
                      {t('bots.pluginHooks.tabDescription')}{' '}
                      {t('bots.pluginHooks.devDocsHint')}{' '}
                      <Button
                        asChild
                        variant="link"
                        className="h-auto p-0 text-xs font-medium text-foreground underline underline-offset-4"
                      >
                        <a
                          href={t('bots.pluginHooks.devDocsUrl')}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          {t('bots.pluginHooks.devDocs')} ↗
                        </a>
                      </Button>
                    </p>
                    <BotPluginsPanel
                      botId={initBotId}
                      botPolicy={watchedPolicy}
                      onBotPolicyChange={setBotPolicy}
                      bindings={watchedBindings}
                      onBindingsChange={setBindings}
                      agents={agentNameList}
                      scope={policyScope}
                      onScopeChange={setPolicyScope}
                      commandSettings={form.watch('command_settings')}
                      onCommandSettingsChange={(value) =>
                        form.setValue('command_settings', value, {
                          shouldDirty: true,
                        })
                      }
                      onAgentCreated={(agent) =>
                        setAgentNameList((items) => [
                          ...items.filter((item) => item.uuid !== agent.uuid),
                          agent,
                        ])
                      }
                      registrationCapability={
                        commandCapabilities[currentAdapter]
                      }
                      dirty={form.formState.isDirty}
                    >
                      <RoutingLayer
                        icon={Puzzle}
                        title={t('bots.routingLayers.processors')}
                        description={
                          <>
                            {t('bots.pluginSubscriptions.description')}{' '}
                            <Button
                              asChild
                              variant="link"
                              className="h-auto p-0 text-xs font-medium text-foreground underline underline-offset-4"
                            >
                              <a
                                href={t('bots.pluginSubscriptions.docsUrl')}
                                target="_blank"
                                rel="noopener noreferrer"
                              >
                                {t('bots.pluginSubscriptions.docs')} ↗
                              </a>
                            </Button>
                          </>
                        }
                        count={pluginProcessorCount}
                      >
                        <PluginProcessorBindings
                          supportedEvents={
                            adapterSupportedEvents[currentAdapter] || []
                          }
                          value={subscriptions.filter(
                            (item) => !isListener(item),
                          )}
                          onChange={(value) =>
                            form.setValue(
                              'plugin_processors',
                              [...value, ...subscriptions.filter(isListener)],
                              { shouldDirty: true },
                            )
                          }
                          agents={agentNameList}
                          onCreated={(agent) =>
                            setAgentNameList((items) => [...items, agent])
                          }
                        />
                      </RoutingLayer>
                      <RoutingLayer
                        icon={Waypoints}
                        title={t('workflows.listeners.title')}
                        description={t('workflows.listeners.description')}
                        count={listenerCount}
                      >
                        <WorkflowListeners
                          value={subscriptions}
                          onChange={(value) =>
                            form.setValue('plugin_processors', value, {
                              shouldDirty: true,
                            })
                          }
                        />
                      </RoutingLayer>
                    </BotPluginsPanel>
                  </TabsContent>
                  <TabsContent value="policy" className="min-w-0">
                    <BotMessagePolicyPanel
                      botPolicy={watchedPolicy}
                      onBotPolicyChange={setBotPolicy}
                      bindings={watchedBindings}
                      onBindingsChange={setBindings}
                      agents={agentNameList}
                      scope={policyScope}
                      onScopeChange={setPolicyScope}
                      adapter={currentAdapter}
                      botUuid={initBotId}
                    />
                  </TabsContent>
                </Tabs>
              </CardContent>
            </Card>
          )}
        </fieldset>
      </form>
      <GuidedTour
        enabled={
          Boolean(initBotId) &&
          active &&
          guideEnabled &&
          !advanced &&
          !assistantHandoff
        }
        storageKey="langbot_bot_detail_guide_v1"
        steps={botGuideSteps}
        testId="bot-detail-guide"
      />
    </Form>
  );
});

export default BotForm;
