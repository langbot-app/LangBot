import { lazy, Suspense, useEffect, useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  ArrowRight,
  Bot,
  Check,
  ChevronDown,
  Loader2,
  MessageCircle,
  Puzzle,
  Sparkles,
  SquareTerminal,
  Waypoints,
} from 'lucide-react';
import { useCurrentWorkspace, userInfo } from '@/app/infra/http';
import { httpClient } from '@/app/infra/http/HttpClient';
import type {
  AgentKind,
  GetAgentMetadataResponseData,
} from '@/app/infra/entities/api';
import { askAssistant } from '@/app/home/components/assistant/assistant-bridge';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { getDefaultValues } from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useWorkspaceQuotaStatus } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';
import { CreateFlow } from '@/app/home/components/create-flow';
import BetaBadge from '@/app/home/components/beta/BetaBadge';
import { presetGraph } from '@/app/home/workflows/lib/presets';
import { LOCAL_AGENT_RUNNER_ID } from '@/app/wizard/utils';
import { Button } from '@/components/ui/button';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form';
import { Input } from '@/components/ui/input';
import EmojiPicker from '@/components/ui/emoji-picker';
import { cn } from '@/lib/utils';
import RunnerSelect from './RunnerSelect';

const ProcessorTypeDiagram = lazy(() => import('./ProcessorTypeDiagram'));

// Command processors are only offered by plugin-specific entry points.
const DEFAULT_KINDS: AgentKind[] = [
  'pipeline',
  'agent',
  'workflow',
  'event_processor',
];
const TYPE_DETAILS = {
  pipeline: {
    icon: MessageCircle,
    emoji: '⚙️',
    title: 'agents.pipelineType',
    purpose: 'pipeline',
    next: 'chatNext',
  },
  agent: {
    icon: Bot,
    emoji: '🤖',
    title: 'agents.agentType',
    purpose: 'agent',
    next: 'agentNext',
  },
  workflow: {
    icon: Waypoints,
    emoji: '🧭',
    title: 'workflows.title',
    purpose: 'workflow',
    next: 'workflowNext',
  },
  event_processor: {
    icon: Puzzle,
    emoji: '🧩',
    title: 'agents.fromPlugin',
    purpose: 'plugin',
    next: 'pluginNext',
  },
  command_processor: {
    icon: SquareTerminal,
    emoji: '⌨️',
    title: 'agents.commandProcessor.type',
    purpose: 'plugin',
    next: 'pluginNext',
  },
} as const;

function PurposePicker({
  kinds,
  kind,
  onChange,
}: {
  kinds: AgentKind[];
  kind: AgentKind;
  onChange: (next: AgentKind) => void;
}) {
  const { t } = useTranslation();
  const [showDiagram, setShowDiagram] = useState(false);
  return (
    <div className="space-y-4">
      <ToggleGroup
        type="single"
        value={kind}
        onValueChange={(value) => {
          if (value) onChange(value as AgentKind);
        }}
        aria-label={t('processorUx.question')}
        spacing={1}
        className="grid w-full items-stretch gap-2"
      >
        {kinds.map((value) => {
          const option = TYPE_DETAILS[value];
          const Icon = option.icon;
          return (
            <ToggleGroupItem
              key={value}
              value={value}
              data-processor-kind={value}
              className="h-auto min-h-20 min-w-0 justify-start gap-4 rounded-(--lb-radius-button) border border-transparent data-[state=on]:border-primary/35 p-3 text-left whitespace-normal shadow-none hover:bg-muted hover:text-foreground data-[state=on]:bg-(--lb-selection) data-[state=on]:text-foreground @lg/flow:px-5 @lg/flow:py-4"
            >
              <span className="grid size-9 shrink-0 place-items-center text-(--lb-link)">
                {value === 'workflow' || value === 'command_processor' ? (
                  <Icon aria-hidden className="size-6" />
                ) : (
                  <img
                    src={
                      '/brand/' +
                      (value === 'pipeline'
                        ? 'chat'
                        : value === 'agent'
                          ? 'bots'
                          : 'extensions') +
                      '.svg'
                    }
                    alt=""
                    className="size-9"
                  />
                )}
              </span>
              <span className="min-w-0 flex-1 space-y-1">
                <span className="flex flex-wrap items-center gap-1.5 font-medium wrap-anywhere">
                  {t(option.title)}
                  {value === 'workflow' && <BetaBadge />}
                </span>
                <span className="block text-sm font-normal leading-relaxed text-pretty text-muted-foreground">
                  {t('processorUx.' + option.purpose)}
                </span>
              </span>
              <span
                className={cn(
                  'grid size-5 shrink-0 place-items-center rounded-full border',
                  value === kind &&
                    'border-primary bg-primary text-primary-foreground',
                )}
              >
                {value === kind && <Check className="size-3.5" aria-hidden />}
              </span>
            </ToggleGroupItem>
          );
        })}
      </ToggleGroup>
      <details
        className="group"
        onToggle={(event) => setShowDiagram(event.currentTarget.open)}
      >
        <summary className="flex w-fit cursor-pointer list-none items-center gap-2 rounded-md py-1 text-sm text-muted-foreground hover:text-foreground">
          {t('agents.diagramHint')}
          <ChevronDown className="size-4 group-open:rotate-180" />
        </summary>
        {showDiagram && (
          <div className="mt-3 overflow-hidden rounded-(--lb-radius-card) bg-muted">
            <Suspense
              fallback={
                <Loader2 className="mx-auto my-8 size-5 animate-spin" />
              }
            >
              <ProcessorTypeDiagram kind={kind} />
            </Suspense>
          </div>
        )}
      </details>
    </div>
  );
}

function uniqueName(base: string, names: string[]) {
  if (!names.includes(base)) return base;
  let suffix = 2;
  while (names.includes(base + ' ' + suffix)) suffix++;
  return base + ' ' + suffix;
}

export default function AgentCreateContent({
  onCreated,
  allowedKinds = DEFAULT_KINDS,
  embedded = false,
}: {
  onCreated: (id: string, kind: AgentKind) => void | Promise<void>;
  allowedKinds?: AgentKind[];
  embedded?: boolean;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const { pipelines, listStatus, refreshPipelines } = useSidebarData();
  const workspace = useCurrentWorkspace();
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const quotas = useWorkspaceQuotaStatus();
  const single = allowedKinds.length === 1;
  const requestedKind =
    !embedded &&
    allowedKinds.find(
      (entry) =>
        params.get('kind') === entry ||
        (entry === 'pipeline' && params.get('kind') === 'chat'),
    );
  const [selection, setSelection] = useState<AgentKind | undefined>(
    requestedKind || undefined,
  );
  // Quotas may arrive after mount. Only change the suggestion, never an
  // explicit deep link, a user's choice or an in-progress form.
  const kind =
    selection ??
    (quotas.pipelines.reached &&
    !quotas.workflows.disabled &&
    allowedKinds.includes('workflow')
      ? 'workflow'
      : allowedKinds[0]);
  const [details, setDetails] = useState(single || !!requestedKind);
  const [metadata, setMetadata] = useState<GetAgentMetadataResponseData>();
  const [metadataFailed, setMetadataFailed] = useState(false);
  const [selectedRunner, setSelectedRunner] = useState('');
  const option = TYPE_DETAILS[kind];
  const title = t(option.title);
  const quota = kind === 'workflow' ? quotas.workflows : quotas.pipelines;
  const blocked = !canManage || quota.disabled;
  const needsRunner = kind !== 'workflow';
  const runnerUsage =
    kind === 'event_processor'
      ? 'event'
      : kind === 'command_processor'
        ? 'command'
        : 'agent';
  const loadMetadata =
    details && needsRunner && !blocked && !metadata && !metadataFailed;
  useEffect(() => {
    if (!loadMetadata) return;
    let cancelled = false;
    httpClient
      .getAgentMetadata()
      .then((data) => {
        if (!cancelled) setMetadata(data);
      })
      .catch(() => {
        if (!cancelled) setMetadataFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [loadMetadata]);

  const runnerSchema = metadata?.runner_config?.stages
    .find((stage) => stage.name === 'runner')
    ?.config.find((item) => item.name === 'id');
  const runnerOptions = useMemo(
    () =>
      runnerUsage === 'command'
        ? (metadata?.command_processors ?? []).map((item) => ({
            name: item.id,
            label: { en_US: item.plugin_id, zh_Hans: item.plugin_id },
          }))
        : runnerUsage === 'event'
          ? (metadata?.event_processors ?? []).map((item) => ({
              name: item.id,
              label: { en_US: item.id, zh_Hans: item.id, ...item.label },
            }))
          : (runnerSchema?.options ?? []),
    [metadata, runnerSchema, runnerUsage],
  );
  const preferredRunner = embedded
    ? null
    : (params.get('runner') ?? params.get('runner_id'));
  const runner =
    [
      selectedRunner,
      preferredRunner,
      ...(runnerUsage === 'agent'
        ? [LOCAL_AGENT_RUNNER_ID, runnerSchema?.default]
        : []),
    ].find(
      (candidate): candidate is string =>
        typeof candidate === 'string' &&
        runnerOptions.some((entry) => entry.name === candidate),
    ) ?? '';
  const needsEngine = runnerUsage === 'agent' && !runnerOptions.length;
  const selectorLabel = t(
    runnerUsage === 'command'
      ? 'agents.commandProcessor.selectPlugin'
      : runnerUsage === 'event'
        ? 'agents.selectProcessorPlugin'
        : 'processorUx.engine',
  );

  const formSchema = z.object({
    name: z
      .string()
      .trim()
      .min(1, { message: t('agents.nameRequired') }),
    emoji: z.string().optional(),
    description: z.string().trim(),
  });
  type FormValues = z.infer<typeof formSchema>;
  const form = useForm<FormValues>({
    resolver: zodResolver(formSchema),
    defaultValues: { name: '', emoji: option.emoji, description: '' },
  });
  const saving = form.formState.isSubmitting;
  const pluginOption =
    runnerUsage !== 'agent' &&
    runnerOptions.find((entry) => entry.name === runner);
  const suggestedName = uniqueName(
    (pluginOption && extractI18nObject(pluginOption.label)) || title,
    pipelines.map((item) => item.name),
  );
  useEffect(() => {
    if (!form.getFieldState('name').isDirty)
      form.setValue('name', suggestedName);
    if (!form.getFieldState('emoji').isDirty)
      form.setValue('emoji', option.emoji);
  }, [form, suggestedName, option.emoji]);

  function changeKind(next: AgentKind) {
    if (kind === next) return;
    setSelectedRunner('');
    setSelection(next);
  }

  async function handleSubmit(values: FormValues) {
    if (blocked || !details || (needsRunner && !runner)) return;
    try {
      if (kind === 'workflow') {
        // The canvas offers templates for a new, empty graph.
        const { workflow } = await httpClient.createWorkflow({
          ...values,
          graph: presetGraph('blank', t),
        });
        await onCreated(workflow.uuid, kind);
        return;
      }

      const stage = metadata?.runner_config?.stages.find(
        (item) => item.name === runner,
      );
      const permissions = runner.startsWith('plugin:')
        ? { allowed_workspace_operations: [] }
        : {};
      const { uuid } = await httpClient.createAgent({
        ...values,
        kind,
        ...(kind === 'pipeline'
          ? { runner_id: runner }
          : { component_ref: runner }),
        ...(kind === 'agent'
          ? {
              config: {
                runner: { id: runner },
                runner_config: {
                  [runner]: stage ? getDefaultValues(stage.config) : {},
                },
                ...permissions,
              },
            }
          : kind === 'event_processor' && runner.startsWith('plugin:')
            ? { config: permissions }
            : {}),
      });
      toast.success(t('agents.createSuccess'));
      await onCreated(uuid, kind);
    } catch (error) {
      toast.error(
        t('agents.createError') +
          String((error as { msg?: string }).msg ?? error),
      );
    }
  }

  const heading =
    !details || embedded
      ? t('agents.eventProcessor.createPageTitle')
      : kind === 'pipeline'
        ? t('pipelines.createPipeline')
        : kind === 'workflow'
          ? t('workflows.market.createFromTemplate')
          : kind === 'event_processor'
            ? t('agents.eventProcessor.create')
            : kind === 'agent'
              ? t('processorUx.createAgent')
              : title;
  const canPlan =
    !details &&
    !embedded &&
    canManage &&
    workspace?.permissions.includes('runtime.operate') &&
    userInfo?.account_uuid;

  return (
    <div className={cn('min-h-0', !embedded && 'h-full overflow-y-auto')}>
      <CreateFlow
        steps={
          single
            ? [t('agents.basicInfo')]
            : [t('processorUx.purpose'), t('agents.basicInfo')]
        }
        step={details && !single ? 1 : 0}
        title={
          embedded ? (details ? title : t('processorUx.question')) : heading
        }
        description={
          !details && !embedded ? t('processorUx.question') : undefined
        }
        compact={embedded}
        aside={
          canPlan ? (
            <Button
              type="button"
              variant="ghost"
              className="-ml-2 h-auto min-h-10 whitespace-normal text-(--lb-link)"
              onClick={() =>
                askAssistant(t('processorUx.plan', { kind: title }))
              }
            >
              <Sparkles />
              {t('workspaceUx.plan')}
            </Button>
          ) : undefined
        }
        onCancel={
          !embedded && !saving ? () => navigate('/home/agents') : undefined
        }
        onBack={
          details && !single && !saving ? () => setDetails(false) : undefined
        }
        actions={
          details ? (
            <Button
              key="create"
              type="submit"
              form="agent-create-form"
              disabled={blocked || saving || (needsRunner && !runner)}
            >
              {saving && (
                <Loader2 className="size-4 animate-spin" aria-hidden />
              )}
              {t('common.create')}
              <ArrowRight aria-hidden />
            </Button>
          ) : (
            <Button
              key="next"
              type="button"
              disabled={blocked}
              onClick={() => {
                setSelection(kind);
                setDetails(true);
              }}
            >
              {t('common.next')}
              <ArrowRight aria-hidden />
            </Button>
          )
        }
      >
        {!details ? (
          <PurposePicker
            kind={kind}
            kinds={allowedKinds}
            onChange={changeKind}
          />
        ) : (
          <Form {...form}>
            <form
              id="agent-create-form"
              onSubmit={form.handleSubmit(handleSubmit)}
              className="space-y-5"
            >
              <div className="space-y-6 rounded-(--lb-radius-card) bg-muted p-4 @lg/flow:p-6 [&_input]:bg-card [&_[role=combobox]]:bg-card">
                <div className="flex items-start gap-3">
                  <FormField
                    control={form.control}
                    name="name"
                    render={({ field }) => (
                      <FormItem className="min-w-0 flex-1">
                        <FormLabel>{t('common.name')}</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            disabled={!canManage || saving}
                            className="h-10"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="emoji"
                    render={({ field }) => (
                      <FormItem className="[&>button]:size-10 [&>button]:text-xl">
                        <FormLabel>{t('common.icon')}</FormLabel>
                        <FormControl>
                          <EmojiPicker
                            value={field.value}
                            onChange={field.onChange}
                            disabled={!canManage || saving}
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>

                {needsRunner && !blocked && (
                  <div className="space-y-2 [&>div]:max-w-none [&_[role=combobox]]:h-10">
                    <p className="text-sm font-medium">{selectorLabel}</p>
                    {metadataFailed ? (
                      <div
                        role="alert"
                        className="flex flex-wrap items-center gap-3 text-sm text-muted-foreground"
                      >
                        {t('common.loadFailed')}
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          onClick={() => setMetadataFailed(false)}
                        >
                          {t('common.retry')}
                        </Button>
                      </div>
                    ) : !metadata ? (
                      <div
                        role="status"
                        className="flex h-10 items-center gap-2 text-sm text-muted-foreground"
                      >
                        <Loader2 className="size-4 animate-spin" />
                        {t('common.loading')}
                      </div>
                    ) : (
                      <>
                        <RunnerSelect
                          key={runnerUsage}
                          usage={runnerUsage}
                          options={runnerOptions}
                          label={selectorLabel}
                          emptyLabel={
                            needsEngine
                              ? t('processorUx.browseEngines')
                              : undefined
                          }
                          value={runner}
                          onValueChange={setSelectedRunner}
                          disabled={saving}
                          installScope={'processor-create-' + runnerUsage}
                          onInstalled={(installed) => {
                            setMetadata({
                              ...metadata,
                              runner_config: installed.configTab,
                            });
                            setSelectedRunner(installed.runner.name);
                          }}
                          onEventProcessorInstalled={(component) => {
                            setMetadata({
                              ...metadata,
                              event_processors: [
                                ...(metadata.event_processors ?? []).filter(
                                  (item) => item.id !== component.id,
                                ),
                                component,
                              ],
                            });
                            setSelectedRunner(component.id);
                          }}
                          onCommandProcessorInstalled={(component) => {
                            setMetadata({
                              ...metadata,
                              command_processors: [
                                ...(metadata.command_processors ?? []).filter(
                                  (item) => item.id !== component.id,
                                ),
                                component,
                              ],
                            });
                            setSelectedRunner(component.id);
                          }}
                        />
                        {!runner && (
                          <p className="text-xs leading-relaxed text-muted-foreground">
                            {t(
                              needsEngine
                                ? 'processorUx.noEngine'
                                : 'processorUx.pick',
                            )}
                          </p>
                        )}
                      </>
                    )}
                  </div>
                )}
                <details className="group">
                  <summary className="flex w-fit cursor-pointer list-none items-center gap-2 rounded-md text-sm text-muted-foreground hover:text-foreground">
                    {t('common.description')}
                    <ChevronDown className="size-4 group-open:rotate-180" />
                  </summary>
                  <FormField
                    control={form.control}
                    name="description"
                    render={({ field }) => (
                      <FormItem className="mt-2">
                        <FormControl>
                          <Input
                            {...field}
                            aria-label={t('common.description')}
                            disabled={!canManage || saving}
                            className="h-10"
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </details>
              </div>
              {!blocked && (!needsRunner || runner) && (
                <p className="text-sm leading-relaxed text-pretty text-muted-foreground">
                  {t(
                    embedded
                      ? 'processorUx.bindNext'
                      : 'processorUx.' + option.next,
                  )}
                </p>
              )}
            </form>
          </Form>
        )}
        {!canManage || quota.reached ? (
          <p role="alert" className="mt-4 text-sm text-destructive">
            {!canManage
              ? t('processorUx.noAccess')
              : t('limitation.createDisabledTooltip', {
                  resource:
                    workspace?.workspace.source === 'cloud_projection'
                      ? t('agents.title')
                      : title,
                  max: quota.max,
                })}
          </p>
        ) : (
          listStatus.pipelines === 'error' && (
            <div
              role="alert"
              className="mt-4 flex flex-wrap items-center gap-3 text-sm text-muted-foreground"
            >
              {t('limitation.quotaCheckFailed')}
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => void refreshPipelines()}
              >
                {t('common.retry')}
              </Button>
            </div>
          )
        )}
      </CreateFlow>
    </div>
  );
}
