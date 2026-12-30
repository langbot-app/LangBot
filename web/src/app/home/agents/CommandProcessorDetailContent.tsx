import { useProcessorHistory } from './components/use-processor-history';
import { useCallback, useEffect, useRef, useState } from 'react';
import { AssistantAction } from '../components/assistant/AssistantAction';
import { useTranslation } from 'react-i18next';
import { Link, useSearchParams } from 'react-router-dom';
import {
  Clock3,
  RefreshCw,
  SquareTerminal,
  Terminal,
  Trash2,
} from 'lucide-react';
import isEqual from 'lodash/isEqual';
import { toast } from 'sonner';
import type {
  Agent,
  CommandOutput,
  CommandProcessorDescriptor,
  ProcessorRun,
  ProcessorRunEvent,
} from '@/app/infra/entities/api';
import { backendClient } from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import EntityLoadState from '@/components/EntityLoadState';
import ProcessorDetailWorkbench from '@/app/home/components/processor-detail/ProcessorDetailWorkbench';
import EntityTitleEditButton from '@/app/home/components/entity-basic-info/EntityTitleEditButton';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';
import { commandProcessorPluginId } from '@/app/home/bots/components/bot-form/command-processors';
import RunnerSelect from './components/RunnerSelect';
import ProcessorRunList from './components/ProcessorRunList';
import CommandDebugPanel, {
  CommandOutputView,
} from './components/CommandDebugPanel';
import {
  formatRunDuration,
  processorRunDuration,
} from './components/processor-run-timing';

import { uiLocale } from '@/i18n/locale';
type CommandParameters = Record<string, Record<string, unknown>>;

function initialCommandConfig(agent: Agent): CommandParameters {
  const config = agent.config?.command_config;
  return config && typeof config === 'object'
    ? (config as CommandParameters)
    : {};
}

function schemaDefaults(component?: CommandProcessorDescriptor) {
  return Object.fromEntries(
    (component?.commands ?? []).map((command) => [
      command.name,
      Object.fromEntries(
        command.config_schema
          .filter((field) => field.default !== undefined)
          .map((field) => [field.name, field.default]),
      ),
    ]),
  ) as CommandParameters;
}

function runInputText(run: ProcessorRun) {
  const input = run.metadata.input_event as { text?: string } | undefined;
  return input?.text ?? run.metadata.command ?? '';
}

export default function CommandProcessorDetailContent({
  agent,
  id,
  canManage,
  canOperate,
  onDelete,
  onEdit,
  onSaved,
}: {
  agent: Agent;
  id: string;
  canManage: boolean;
  canOperate: boolean;
  onDelete: () => void;
  onEdit: () => void;
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const [params] = useSearchParams();
  const viewingRuns = params.get('tab') === 'logs';
  const [components, setComponents] = useState<CommandProcessorDescriptor[]>(
    [],
  );
  const [pluginId, setPluginId] = useState(commandProcessorPluginId(agent));
  const [parameters, setParameters] = useState<CommandParameters>(
    initialCommandConfig(agent),
  );
  const [saved, setSaved] = useState({
    pluginId: commandProcessorPluginId(agent),
    parameters: initialCommandConfig(agent),
  });
  const [loaded, setLoaded] = useState(false);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const validators = useRef<Record<string, () => Promise<boolean>>>({});

  const [selected, setSelected] = useState<ProcessorRun | null>(null);
  const [events, setEvents] = useState<ProcessorRunEvent[]>([]);
  const requestVersion = useRef(0);

  const load = useCallback(async () => {
    setFailed(false);
    try {
      const metadata = await backendClient.getAgentMetadata();
      setComponents(metadata.command_processors ?? []);
      setLoaded(true);
    } catch {
      setFailed(true);
      return;
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  const openRun = useCallback(
    async (run: ProcessorRun) => {
      const version = ++requestVersion.current;
      setSelected(run);
      setEvents([]);
      try {
        const page = await backendClient.getProcessorRunEvents(id, run.run_id);
        if (version !== requestVersion.current) return;
        setSelected(page.run);
        setEvents(page.items ?? []);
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
    cursor,
    pagingRuns,
    refreshRuns,
    loadMoreRuns,
  } = useProcessorHistory(id, viewingRuns, openRun);

  const component = components.find((item) => item.plugin_id === pluginId);
  const available = Boolean(component);
  const dirty =
    pluginId !== saved.pluginId || !isEqual(parameters, saved.parameters);

  async function save() {
    if (!canManage || saving || !component) return false;
    for (const validate of Object.values(validators.current)) {
      if (!(await validate())) return false;
    }
    setSaving(true);
    try {
      await backendClient.updateAgent(id, {
        component_ref: component.id,
        config: {
          plugin: { id: component.plugin_id },
          command_config: parameters,
        },
      });
      toast.success(t('agents.saveSuccess'));
      setSaved({ pluginId, parameters });
      onSaved();
      return true;
    } catch {
      toast.error(t('agents.saveError'));
      return false;
    } finally {
      setSaving(false);
    }
  }

  function selectPlugin(value: string, next?: CommandProcessorDescriptor) {
    const descriptor =
      next ??
      components.find((item) => item.id === value || item.plugin_id === value);
    const nextPluginId = descriptor?.plugin_id ?? value.replace(/^plugin:/, '');
    setPluginId(nextPluginId);
    setParameters(schemaDefaults(descriptor));
    validators.current = {};
  }

  if (!loaded) return <EntityLoadState error={failed} onRetry={load} />;

  const options = components.map((item) => ({
    name: item.id,
    label: { en_US: item.plugin_id, zh_Hans: item.plugin_id },
  }));
  const selectedRef = pluginId ? `plugin:${pluginId}` : '';
  if (pluginId && !available)
    options.push({
      name: selectedRef,
      label: {
        en_US: t('agents.commandProcessor.unavailable'),
        zh_Hans: t('agents.commandProcessor.unavailable'),
      },
    });
  const outputs = events
    .filter((event) => event.type === 'command.output')
    .map((event) => event.data as CommandOutput);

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
              runLabel={(run) => runInputText(run)}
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
                    {t('agents.commandProcessor.noRuns')}
                    {canManage && (
                      <Button asChild variant="link" className="h-auto px-0">
                        <Link to="/home/bots">
                          {t('agents.commandProcessor.bindBot')}
                        </Link>
                      </Button>
                    )}
                  </p>
                </div>
              ) : (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-3 pb-2">
                    <div className="space-y-1.5">
                      <code className="text-sm font-medium">
                        {runInputText(selected)}
                      </code>
                      <p className="text-xs text-muted-foreground">
                        {new Date(selected.created_at * 1000).toLocaleString(
                          uiLocale(),
                        )}
                        {' · '}
                        {t(
                          selected.metadata.source === 'debug'
                            ? 'agents.commandProcessor.sourceDebug'
                            : 'agents.commandProcessor.sourcePlatform',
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
                  <section className="space-y-2">
                    <h3 className="text-sm font-medium">
                      {t('agents.commandProcessor.outputs')}
                    </h3>
                    {outputs.length === 0 ? (
                      <p className="text-xs text-muted-foreground">
                        {t('agents.commandProcessor.noOutput')}
                      </p>
                    ) : (
                      outputs.map((output, index) => (
                        <div
                          key={index}
                          className="rounded-(--lb-radius-button) bg-muted/70 px-3 py-2"
                        >
                          <CommandOutputView output={output} />
                        </div>
                      ))
                    )}
                  </section>
                  {selected.status === 'failed' && selected.status_reason && (
                    <Alert variant="destructive">
                      <AlertDescription className="break-words">
                        {selected.status_reason}
                      </AlertDescription>
                    </Alert>
                  )}
                </>
              )}
            </div>
          </div>
        </div>
      </div>
    );

  return (
    <>
      <form
        id="command-processor-form"
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      />
      <ProcessorDetailWorkbench
        summary={{
          id,
          kind: 'command_processor',
          description: agent.description,
          runner: saved.pluginId,
          commands: components
            .find((item) => item.plugin_id === saved.pluginId)
            ?.commands.map((command) => command.name),
        }}
        configActions={
          !dirty && !saving && <AssistantAction task="configure" />
        }
        title={`${agent.emoji || '⌨️'} ${agent.name}`}
        titleBadge={
          <Badge
            variant="outline"
            className="gap-1.5 border-sky-500/20 bg-sky-500/10 text-sky-700 dark:text-sky-300"
          >
            <SquareTerminal className="size-3.5" />
            {t('agents.commandProcessor.type')}
          </Badge>
        }
        titleAction={
          canManage ? <EntityTitleEditButton onClick={onEdit} /> : undefined
        }
        titleControls={
          <div className="w-full">
            <RunnerSelect
              usage="command"
              options={options}
              value={selectedRef}
              label={t('agents.commandProcessor.plugin')}
              disabled={!canManage || saving}
              installScope={`command-processor:${id}`}
              onValueChange={(value) => selectPlugin(value)}
              onCommandProcessorInstalled={(installed) => {
                setComponents((current) => [
                  ...current.filter((item) => item.id !== installed.id),
                  installed,
                ]);
                selectPlugin(installed.id, installed);
              }}
            />
          </div>
        }
        status={
          pluginId && !available
            ? { label: t('agents.commandProcessor.unavailable'), tone: 'error' }
            : undefined
        }
        saveLabel={t('common.save')}
        saveFormId="command-processor-form"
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
        configTitle={t('agents.commandProcessor.type')}
        configIcon={
          <SquareTerminal className="size-4 text-sky-600 dark:text-sky-400" />
        }
        monitoring={{
          label: t('pipelines.monitoring.title'),
          workbenchLabel: t('pipelines.monitoring.workbench'),
          content: logsContent,
        }}
        configContent={
          <div className="h-full space-y-4 overflow-y-auto">
            <p className="text-sm leading-6 text-muted-foreground">
              {t('agents.commandProcessor.notice')}{' '}
              {canManage && (
                <Button asChild variant="link" className="h-auto px-0 text-xs">
                  <Link to="/home/bots">
                    {t('agents.commandProcessor.bindBot')}
                  </Link>
                </Button>
              )}
            </p>
            {!component ? (
              <p className="text-sm text-muted-foreground">
                {t('agents.commandProcessor.selectPlugin')}
              </p>
            ) : (
              <fieldset disabled={!canManage || saving} className="space-y-4">
                {component.commands.map((command) => (
                  <section key={command.name} className="space-y-3 py-3">
                    <div className="flex items-center gap-2">
                      <Terminal className="size-4 text-muted-foreground" />
                      <span className="font-mono text-sm font-medium">
                        {command.name}
                      </span>
                      <span className="text-xs text-muted-foreground">
                        {extractI18nObject({
                          en_US: command.name,
                          zh_Hans: command.name,
                          ...command.label,
                        })}
                      </span>
                    </div>
                    {command.description && (
                      <p className="text-xs text-muted-foreground">
                        {extractI18nObject({
                          en_US: '',
                          zh_Hans: '',
                          ...command.description,
                        })}
                      </p>
                    )}
                    {command.config_schema.length === 0 ? (
                      <p className="text-xs text-muted-foreground">
                        {t('agents.commandProcessor.noSettings')}
                      </p>
                    ) : (
                      <DynamicFormComponent
                        key={`${pluginId}:${command.name}`}
                        itemConfigList={command.config_schema}
                        initialValues={parameters[command.name] ?? {}}
                        onSubmit={(values) =>
                          setParameters((current) => ({
                            ...current,
                            [command.name]: values as Record<string, unknown>,
                          }))
                        }
                        onValidate={(fn) => {
                          validators.current[command.name] = fn;
                        }}
                      />
                    )}
                  </section>
                ))}
              </fieldset>
            )}
          </div>
        }
        debugTitle={
          canOperate ? t('agents.commandProcessor.debugTitle') : undefined
        }
        debugDescription={t('agents.commandProcessor.debugNotice')}
        debugContent={
          canOperate ? (
            !component ? (
              <Alert className="m-3 w-auto">
                <AlertDescription>
                  {t('agents.commandProcessor.selectPlugin')}
                </AlertDescription>
              </Alert>
            ) : (
              <CommandDebugPanel
                key={component.id}
                processorId={id}
                component={component}
                hasUnsavedChanges={dirty}
                beforeRun={save}
                onRunFinished={() => void refreshRuns()}
              />
            )
          ) : undefined
        }
        unsavedLabel={t('pipelines.unsavedChanges')}
      />
    </>
  );
}
