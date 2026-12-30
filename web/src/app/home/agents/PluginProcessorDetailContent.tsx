import { useProcessorHistory } from './components/use-processor-history';
import { spaceLink } from '@/lib/space-link';
import GuidedTour, {
  type GuidedTourStep,
} from '@/app/home/components/guided-tour/GuidedTour';
import EntityLoadState from '@/components/EntityLoadState';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AssistantAction } from '../components/assistant/AssistantAction';
import { useTranslation } from 'react-i18next';
import { Link, useSearchParams } from 'react-router-dom';
import { eventPatternLabel } from '@/app/home/components/event-patterns/event-pattern-groups';
import { RefreshCw, Trash2, Clock3, Puzzle } from 'lucide-react';
import isEqual from 'lodash/isEqual';
import { toast } from 'sonner';
import type {
  Agent,
  AgentPlatformTool,
  RunnerDescriptor,
  ProcessorRun,
  ProcessorRunEvent,
} from '@/app/infra/entities/api';
import { backendClient } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { Badge } from '@/components/ui/badge';
import { Alert, AlertDescription } from '@/components/ui/alert';
import ProcessorDetailWorkbench from '@/app/home/components/processor-detail/ProcessorDetailWorkbench';
import EntityTitleEditButton from '@/app/home/components/entity-basic-info/EntityTitleEditButton';
import AgentDebugPanel from './components/AgentDebugPanel';
import PluginProcessorTrace, {
  ProcessorPayload,
} from './components/PluginProcessorTrace';
import ProcessorRunList from './components/ProcessorRunList';
import {
  processorRunDuration,
  formatRunDuration,
} from './components/processor-run-timing';
import PluginProcessorSettings from './components/PluginProcessorSettings';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';

import { uiLocale } from '@/i18n/locale';
export default function PluginProcessorDetailContent({
  agent,
  id,
  canManage,
  canOperate,
  availableEventTypes,
  onDelete,
  onEdit,
  onSaved,
}: {
  agent: Agent;
  id: string;
  canManage: boolean;
  canOperate: boolean;
  availableEventTypes: string[];
  onDelete: () => void;
  onEdit: () => void;
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = searchParams.get('tab');
  const viewingRuns = tab === 'logs';
  const [visitedConfig, setVisitedConfig] = useState(tab === 'config');
  if (tab === 'config' && !visitedConfig) setVisitedConfig(true);
  const setActiveTab = useCallback(
    (tab: string) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          next.set('tab', tab);
          return next;
        },
        { preventScrollReset: true },
      );
    },
    [setSearchParams],
  );
  const [platformTools, setPlatformTools] = useState<AgentPlatformTool[]>([]);
  const toolLabels = Object.fromEntries(
    platformTools.map((tool) => [tool.name, extractI18nObject(tool.label)]),
  );
  const [components, setComponents] = useState<RunnerDescriptor[]>([]);
  const [componentRef, setComponentRef] = useState(agent.component_ref ?? '');
  const initialParameters =
    (
      (agent.config?.runner_config ?? {}) as Record<
        string,
        Record<string, unknown>
      >
    )[agent.component_ref ?? ''] ?? {};
  const [parameters, setParameters] = useState(initialParameters);
  const [savedConfig, setSavedConfig] = useState({
    componentRef,
    parameters: initialParameters,
  });
  const [needsInitialSave, setNeedsInitialSave] = useState(
    Boolean(agent.component_ref) && !agent.supported_event_patterns?.length,
  );
  const dirty =
    needsInitialSave ||
    componentRef !== savedConfig.componentRef ||
    !isEqual(parameters, savedConfig.parameters);
  const [selected, setSelected] = useState<ProcessorRun | null>(null);
  const [events, setEvents] = useState<ProcessorRunEvent[]>([]);
  const [eventCursor, setEventCursor] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [initialLoadComplete, setInitialLoadComplete] = useState(false);
  const [saving, setSaving] = useState(false);
  const [pagingEvents, setPagingEvents] = useState(false);
  const [failed, setFailed] = useState(false);
  const validate = useRef<(() => Promise<boolean>) | null>(null);
  const requestVersion = useRef(0);
  const component = components.find((item) => item.id === componentRef);
  const available = Boolean(component);
  const hasParameters = Boolean(component?.config_schema.length);
  const guideSteps = useMemo<GuidedTourStep[]>(
    () => [
      {
        id: 'select',
        target: '#event-processor-component',
        title: t('guidedTour.pluginProcessor.select.title'),
        description: t('guidedTour.pluginProcessor.select.description'),
        onEnter: () => setActiveTab('config'),
        action: {
          href: spaceLink(
            'https://space.langbot.app/market?type=plugin&component=Runner&runner_usage=event',
            'event_runner',
          ),
          label: t('guidedTour.runner.select.action'),
        },
      },
      ...(hasParameters
        ? [
            {
              id: 'parameters',
              target: '[data-guide="event-processor-form-config"]',
              title: t('guidedTour.pluginProcessor.parameters.title'),
              description: t(
                'guidedTour.pluginProcessor.parameters.description',
              ),
              onEnter: () => setActiveTab('config'),
            },
          ]
        : []),
      ...(canOperate && available
        ? [
            {
              id: 'debug',
              target: '[data-guide="event-processor-form-debug"]',
              title: t('guidedTour.pluginProcessor.debug.title'),
              description: t('guidedTour.eventDebugDescription'),
              onEnter: () => setActiveTab('debug'),
            },
          ]
        : []),
      {
        id: 'logs',
        target: '[data-guide="event-processor-form-monitoring"]',
        title: t('guidedTour.pluginProcessor.logs.title'),
        description: t('guidedTour.pluginProcessor.logs.description'),
        onEnter: () => setActiveTab('logs'),
      },
      ...(available
        ? [
            {
              id: 'save',
              target: '[data-guide="event-processor-form-save"]',
              title: t('guidedTour.pluginProcessor.save.title'),
              description: t('guidedTour.pluginProcessor.save.description'),
              onEnter: () => setActiveTab('config'),
            },
          ]
        : []),
    ],
    [t, available, hasParameters, canOperate, setActiveTab],
  );

  const applyInstalledProcessor = useCallback(
    (component: RunnerDescriptor) => {
      setComponents((current) => [
        ...current.filter((item) => item.id !== component.id),
        component,
      ]);
      setComponentRef(component.id);
      setParameters(
        Object.fromEntries(
          (component.config_schema ?? [])
            .filter((field) => field.default !== undefined)
            .map((field) => [field.name, field.default]),
        ),
      );
      setActiveTab('config');
      validate.current = null;
    },
    [setActiveTab],
  );

  const load = useCallback(async () => {
    setLoading(true);
    setFailed(false);
    try {
      const metadata = await backendClient.getAgentMetadata();
      setComponents(metadata.event_processors ?? []);
      setPlatformTools(metadata.platform_tools ?? []);
      setInitialLoadComplete(true);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(
    () => () => {
      requestVersion.current += 1;
    },
    [id],
  );

  const openRun = useCallback(
    async (run: ProcessorRun) => {
      const version = ++requestVersion.current;
      setSelected(run);
      setEvents([]);
      setEventCursor(null);
      try {
        const page = await backendClient.getProcessorRunEvents(id, run.run_id);
        if (version !== requestVersion.current) return;
        setSelected(page.run);
        setEvents(page.items);
        setEventCursor(page.has_more ? page.next_cursor : null);
      } catch {
        if (version === requestVersion.current)
          toast.error(t('agents.eventProcessor.loadError'));
      }
    },
    [id, t],
  );

  const {
    state: historyState,
    runs,
    setRuns,
    cursor,
    pagingRuns,
    refreshRuns,
    loadMoreRuns,
  } = useProcessorHistory(id, viewingRuns, openRun);

  async function loadMoreEvents() {
    if (!selected || eventCursor === null || pagingEvents) return;
    setPagingEvents(true);
    const runId = selected.run_id;
    const version = requestVersion.current;
    try {
      const page = await backendClient.getProcessorRunEvents(
        id,
        runId,
        eventCursor,
      );
      if (version !== requestVersion.current) return;
      setEvents((current) => [...current, ...page.items]);
      setEventCursor(page.has_more ? page.next_cursor : null);
    } catch {
      toast.error(t('agents.eventProcessor.loadError'));
    } finally {
      setPagingEvents(false);
    }
  }

  useEffect(() => {
    if (!viewingRuns || historyState !== 'ready') return;
    let cancelled = false;
    let busy = false;
    const timer = window.setInterval(async () => {
      if (busy || document.hidden) return;
      busy = true;
      try {
        const page = await backendClient.getProcessorRuns(id);
        if (cancelled) return;
        setRuns((current) =>
          [
            ...new Map(
              [...current, ...page.items].map((run) => [run.run_id, run]),
            ).values(),
          ].sort((a, b) => b.created_at - a.created_at),
        );
        if (!selected && page.items[0]) await openRun(page.items[0]);
        if (
          selected &&
          !['completed', 'failed', 'cancelled'].includes(selected.status) &&
          eventCursor === null
        ) {
          const trace = await backendClient.getProcessorRunEvents(
            id,
            selected.run_id,
            events.at(-1)?.sequence,
          );
          if (cancelled) return;
          setSelected(trace.run);
          setEvents((current) => [
            ...new Map(
              [...current, ...trace.items].map((event) => [
                event.sequence,
                event,
              ]),
            ).values(),
          ]);
          setEventCursor(trace.has_more ? trace.next_cursor : null);
        }
      } catch {
        /* Keep existing records visible across transient refresh failures. */
      } finally {
        busy = false;
      }
    }, 3000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [
    viewingRuns,
    historyState,
    id,
    selected,
    eventCursor,
    events,
    openRun,
    setRuns,
  ]);

  async function save() {
    if (!canManage || saving || !component) return false;
    if (!((await validate.current?.()) ?? true)) {
      setActiveTab('config');
      return false;
    }
    setSaving(true);
    try {
      await backendClient.updateAgent(id, {
        component_ref: componentRef,
        config: {
          ...agent.config,
          runner: { id: componentRef },
          runner_config: { [componentRef]: parameters },
        },
      });
      toast.success(t('agents.saveSuccess'));
      onSaved();
      setSavedConfig({ componentRef, parameters });
      setNeedsInitialSave(false);
      await load();
      return true;
    } catch {
      toast.error(t('agents.saveError'));
      return false;
    } finally {
      setSaving(false);
    }
  }

  const logsContent =
    historyState !== 'ready' ? (
      <EntityLoadState error={historyState === 'error'} onRetry={refreshRuns} />
    ) : (
      <div
        data-testid="processor-run-history"
        className="flex flex-col gap-4 @3xl/history:h-full @3xl/history:min-h-0"
      >
        <div className="flex shrink-0 items-center justify-between gap-2">
          <span className="text-sm font-medium">
            {t('agents.eventProcessor.runs')}{' '}
            <span className="text-muted-foreground">({runs.length})</span>
          </span>
          <Button
            variant="outline"
            size="sm"
            aria-label={t('agents.eventProcessor.refresh')}
            onClick={() => void refreshRuns()}
          >
            <RefreshCw className="size-4" />
            {t('agents.eventProcessor.refresh')}
          </Button>
        </div>
        <div className="grid grid-cols-1 gap-5 @3xl/history:min-h-0 @3xl/history:flex-1 @3xl/history:grid-cols-[minmax(15rem,0.8fr)_minmax(0,2fr)]">
          {runs.length > 0 && (
            <ProcessorRunList
              className="max-h-64 space-y-1 overflow-y-auto rounded-(--lb-radius-card) bg-muted p-1.5 @3xl/history:max-h-none @3xl/history:h-full"
              runs={runs}
              selectedId={selected?.run_id}
              onSelect={(run) => void openRun(run)}
              footer={
                cursor !== null ? (
                  <Button
                    className="w-full"
                    variant="ghost"
                    disabled={pagingRuns}
                    onClick={() => void loadMoreRuns()}
                  >
                    {t('agents.eventProcessor.loadMore')}
                  </Button>
                ) : undefined
              }
            />
          )}
          {/* Phones scroll the page, not a box inside it (LANG-894). */}
          <div className="min-w-0 wrap-anywhere @3xl/history:min-h-0 @3xl/history:overflow-y-auto only:col-span-full">
            <div className="space-y-4 pr-2">
              {!selected ? (
                <div className="space-y-2 rounded-(--lb-radius-card) bg-muted/60 p-5 text-sm text-muted-foreground">
                  <p>
                    {loading
                      ? t('common.loading')
                      : t('agents.eventProcessor.noRuns')}
                    {canManage && (
                      <Button asChild variant="link" className="h-auto px-0">
                        <Link to="/home/bots">
                          {t('agents.eventProcessor.bindBot')}
                        </Link>
                      </Button>
                    )}
                  </p>
                </div>
              ) : (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-3 pb-2">
                    <div className="space-y-1.5">
                      <p className="font-medium">
                        {eventPatternLabel(
                          selected.metadata.event_type ?? '',
                          t,
                        )}
                      </p>
                      <p className="text-xs text-muted-foreground">
                        {new Date(selected.created_at * 1000).toLocaleString(
                          uiLocale(),
                        )}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-3">
                      {(selected.status === 'failed' ||
                        selected.status === 'timeout') && (
                        <AssistantAction
                          task="diagnose"
                          reference={selected.run_id}
                        />
                      )}
                      {processorRunDuration(selected) !== null && (
                        <span className="flex items-center gap-1.5 text-xs tabular-nums text-muted-foreground">
                          <Clock3 className="size-3.5" />
                          {formatRunDuration(processorRunDuration(selected)!)}
                        </span>
                      )}
                      <Badge status={selected.status}>
                        {t(`agents.eventProcessor.status_${selected.status}`, {
                          defaultValue: selected.status,
                        })}
                      </Badge>
                    </div>
                  </div>
                  <div className="space-y-2 py-2">
                    <h3 className="text-sm font-medium">
                      {t('agents.eventProcessor.input')}
                    </h3>
                    <ProcessorPayload
                      title={t('agents.monitoring.eventData')}
                      value={selected.metadata.input_event}
                    />
                    {selected.metadata.delivery != null && (
                      <ProcessorPayload
                        title={t('agents.eventProcessor.destination')}
                        value={selected.metadata.delivery}
                      />
                    )}
                  </div>
                  <section className="space-y-3">
                    <h2 className="flex items-center gap-2 text-sm font-medium">
                      <Puzzle className="size-4 text-amber-600 dark:text-amber-400" />
                      {t('agents.eventProcessor.type')} ·{' '}
                      {t('agents.eventProcessor.logsTab')}
                    </h2>
                    <PluginProcessorTrace
                      events={events}
                      toolLabels={toolLabels}
                    />
                  </section>
                  {selected.status === 'failed' && selected.status_reason && (
                    <Alert variant="destructive">
                      <AlertDescription className="break-words">
                        {selected.status_reason}
                      </AlertDescription>
                    </Alert>
                  )}
                  {eventCursor !== null && (
                    <Button
                      variant="ghost"
                      disabled={pagingEvents}
                      onClick={() => void loadMoreEvents()}
                    >
                      {t('agents.eventProcessor.loadMore')}
                    </Button>
                  )}
                </>
              )}
            </div>
          </div>
        </div>
      </div>
    );

  if (!initialLoadComplete)
    return <EntityLoadState error={failed} onRetry={() => void load()} />;

  return (
    <>
      <form
        id="event-processor-form"
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      />
      <GuidedTour
        enabled={
          canManage &&
          visitedConfig &&
          (tab === 'config' || tab === 'debug' || viewingRuns)
        }
        storageKey="langbot_plugin_processor_setup_guide_v1"
        steps={guideSteps}
        testId="plugin-processor-setup-guide"
      />
      <ProcessorDetailWorkbench
        summary={{
          id,
          kind: 'event_processor',
          description: agent.description,
          runner: savedConfig.componentRef,
          events: agent.supported_event_patterns,
        }}
        configActions={
          !dirty && !saving && <AssistantAction task="configure" />
        }
        title={`${agent.emoji || '🧩'} ${agent.name}`}
        titleBadge={
          <Badge
            variant="outline"
            className="gap-1.5 border-amber-500/20 bg-amber-500/10 text-amber-700 dark:text-amber-300"
          >
            <Puzzle className="size-3.5" />
            {t('agents.eventProcessor.type')}
          </Badge>
        }
        titleAction={
          canManage ? <EntityTitleEditButton onClick={onEdit} /> : undefined
        }
        titleControls={
          <PluginProcessorSettings
            installScope={`event-processor:${id}`}
            onInstalled={applyInstalledProcessor}
            components={components}
            value={componentRef}
            disabled={!canManage || saving || loading}
            onChange={(value) => {
              setComponentRef(value);
              setActiveTab('config');
              const descriptor = components.find((item) => item.id === value);
              setParameters(
                Object.fromEntries(
                  (descriptor?.config_schema ?? [])
                    .filter((field) => field.default !== undefined)
                    .map((field) => [field.name, field.default]),
                ),
              );
              validate.current = null;
            }}
          />
        }
        status={
          !loading && componentRef && !available
            ? { label: t('agents.eventProcessor.unavailable'), tone: 'error' }
            : undefined
        }
        saveLabel={t('common.save')}
        saveFormId="event-processor-form"
        canSave={canManage && available}
        isDirty={dirty}
        isSaving={saving}
        headerActions={
          canManage ? (
            <Button
              variant="ghost"
              size="icon"
              className="text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
              aria-label={t('common.delete')}
              disabled={saving}
              onClick={onDelete}
            >
              <Trash2 className="size-4" />
            </Button>
          ) : undefined
        }
        configTitle={t('agents.eventProcessor.type')}
        configIcon={
          <Puzzle className="size-4 text-amber-600 dark:text-amber-400" />
        }
        monitoring={{
          label: t('pipelines.monitoring.title'),
          workbenchLabel: t('pipelines.monitoring.workbench'),
          content: logsContent,
        }}
        configContent={
          <div className="h-full overflow-y-auto">
            {!component ? (
              <p className="text-sm text-muted-foreground">
                {t('agents.eventProcessor.selectComponent')}
              </p>
            ) : component.config_schema.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                {t('agents.eventProcessor.noSettings')}
              </p>
            ) : (
              <fieldset disabled={!canManage || saving}>
                <DynamicFormComponent
                  key={componentRef}
                  itemConfigList={component.config_schema}
                  initialValues={parameters}
                  onSubmit={(values) =>
                    setParameters(values as Record<string, unknown>)
                  }
                  onValidate={(fn) => {
                    validate.current = fn;
                  }}
                />
              </fieldset>
            )}
          </div>
        }
        debugTitle={canOperate ? t('agents.debugTab') : undefined}
        debugDescription={t('agents.eventProcessor.debugNotice')}
        debugContent={
          canOperate ? (
            !component ? (
              <Alert className="m-3 w-auto">
                <AlertDescription>
                  {t('agents.eventProcessor.selectToDebug')}
                </AlertDescription>
              </Alert>
            ) : (
              <AgentDebugPanel
                agentId={id}
                processor
                platformTools={platformTools}
                hasUnsavedChanges={dirty}
                beforeRun={save}
                onRunFinished={() => {
                  void refreshRuns();
                }}
                supportedEventPatterns={component.supported_event_patterns}
                availableEventTypes={availableEventTypes}
              />
            )
          ) : undefined
        }
        unsavedLabel={t('pipelines.unsavedChanges')}
      />
    </>
  );
}
