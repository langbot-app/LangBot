import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import TemplateImportError from '@/app/home/components/processor-detail/TemplateImportError';
import {
  AlertTriangle,
  Bot,
  ChevronDown,
  Languages,
  Loader2,
  MessagesSquare,
  Plus,
  Search,
  Workflow,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import {
  Item,
  ItemContent,
  ItemDescription,
  ItemMedia,
  ItemTitle,
} from '@/components/ui/item';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useCurrentWorkspace } from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { cn } from '@/lib/utils';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { getDefaultValues } from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import type {
  LibraryPrompt,
  PromptMessage,
} from '@/app/infra/entities/space-share';
import type { PipelineConfigStage } from '@/app/infra/entities/pipeline';
import type { IDynamicFormItemOption } from '@/app/infra/entities/form/dynamic';
import {
  pickPromptVersion,
  promptLanguageName,
  promptVersions,
} from '@/app/home/components/space-share/prompt-i18n';
import {
  mergePromptMessages,
  parsePromptRef,
  promptFieldNames,
  type PromptApplyMode,
} from '@/app/home/components/space-share/apply-prompt';

type TargetKind = 'pipeline' | 'agent';
const NEW_TARGET = '__new__';

type Config = Record<string, any>;

/**
 * Where a target keeps its runner id and per-runner parameters: Pipelines
 * under `ai.runner` / `ai.runner_config`, Agents under `runner` /
 * `runner_config`.
 */
function runnerContainer(kind: TargetKind, config: Config): Config {
  return kind === 'pipeline' ? (config.ai ?? {}) : config;
}

function runnerSection(kind: TargetKind, config: Config) {
  const container = runnerContainer(kind, config);
  const runnerId = String(container.runner?.id ?? '');
  return {
    runnerId,
    params: (container.runner_config?.[runnerId] ?? null) as Config | null,
  };
}

/** The config with `params` written as the runner's parameters. */
function withRunnerParams(
  kind: TargetKind,
  config: Config,
  runnerId: string,
  params: Config,
): Config {
  const container = runnerContainer(kind, config);
  const next = {
    ...container,
    runner_config: { ...(container.runner_config ?? {}), [runnerId]: params },
  };
  return kind === 'pipeline' ? { ai: next } : next;
}

function highlight(text: string) {
  return text.split(/(\{\{[^}]+\}\})/g).map((part, i) =>
    /^\{\{[^}]+\}\}$/.test(part) ? (
      <span
        key={i}
        className="rounded bg-amber-100 px-0.5 text-amber-800 dark:bg-amber-900/40 dark:text-amber-200"
      >
        {part}
      </span>
    ) : (
      <span key={i}>{part}</span>
    ),
  );
}

interface LoadedTarget {
  id: string;
  config: Config;
  runnerId: string;
  runnerLabel: string;
  field: string | null;
  current: PromptMessage[];
}

/**
 * Landing page for "use this prompt" links from LangBot Space (LANG-787):
 * `/home/use-prompt?prompt=<author>/<name>`. The member picks an existing
 * Pipeline / Agent or creates one, and the prompt is written into the
 * runner's prompt field before the target opens.
 */
export default function UsePromptPage() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const ref = parsePromptRef(searchParams.get('prompt'));
  const workspace = useCurrentWorkspace();
  const [attempt, setAttempt] = useState(0);
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const { pipelines, refreshPipelines } = useSidebarData();

  const [prompt, setPrompt] = useState<LibraryPrompt | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [chosenLanguage, setChosenLanguage] = useState<string | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);

  const [targetKind, setTargetKind] = useState<TargetKind>('pipeline');
  const [selectedId, setSelectedId] = useState<string>(NEW_TARGET);
  const [query, setQuery] = useState('');
  const [newName, setNewName] = useState('');
  const [newRunner, setNewRunner] = useState('');
  const [mode, setMode] = useState<PromptApplyMode>('replace');
  const [pipelineStages, setPipelineStages] = useState<PipelineConfigStage[]>(
    [],
  );
  const [agentStages, setAgentStages] = useState<PipelineConfigStage[]>([]);
  const [schemaLoaded, setSchemaLoaded] = useState(false);
  const [target, setTarget] = useState<LoadedTarget | null>(null);
  const currentPrompt = useRef<HTMLDivElement>(null);
  const [targetLoading, setTargetLoading] = useState(false);
  const [targetError, setTargetError] = useState('');
  const [applying, setApplying] = useState(false);

  // Prompt
  useEffect(() => {
    setLoadError(null);
    setPrompt(null);
    setChosenLanguage(null);
    setPreviewOpen(false);
    if (!ref) return;
    let cancelled = false;
    httpClient
      .getLibraryPrompt(ref.author, ref.name)
      .then((res) => {
        if (cancelled) return;
        if (!res?.prompt) {
          setLoadError('');
          return;
        }
        setPrompt(res.prompt);
        setTargetKind(res.prompt.kind === 'agent' ? 'agent' : 'pipeline');
        setNewName(extractI18nObject(res.prompt.label) || res.prompt.name);
      })
      .catch((err) => {
        if (!cancelled)
          setLoadError(String((err as { msg?: string })?.msg || ''));
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ref?.author, ref?.name, attempt]);

  // Runner schemas for both target kinds
  useEffect(() => {
    let cancelled = false;
    Promise.allSettled([
      httpClient.getGeneralPipelineMetadata(),
      httpClient.getAgentMetadata(),
    ]).then(([pipelineMeta, agentMeta]) => {
      if (cancelled) return;
      if (pipelineMeta.status === 'fulfilled') {
        setPipelineStages(
          pipelineMeta.value.configs.find((c) => c.name === 'ai')?.stages ?? [],
        );
      }
      if (agentMeta.status === 'fulfilled') {
        setAgentStages(agentMeta.value.runner_config?.stages ?? []);
      }
      setSchemaLoaded(true);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const stages = targetKind === 'pipeline' ? pipelineStages : agentStages;
  const stageOf = (runnerId: string) =>
    stages.find((s) => s.name === runnerId) ?? null;

  // Runners that have a prompt field, labelled from the runner selector.
  const runnerOptions = useMemo(() => {
    const selector = stages
      .find((s) => s.name === 'runner')
      ?.config.find((item) => item.name === 'id');
    const options: IDynamicFormItemOption[] = selector?.options ?? [];
    return options.filter(
      (o) => promptFieldNames(stages.find((s) => s.name === o.name)).length > 0,
    );
  }, [stages]);
  const runnerLabel = (runnerId: string) => {
    const option = (
      stages
        .find((s) => s.name === 'runner')
        ?.config.find((item) => item.name === 'id')?.options ?? []
    ).find((o) => o.name === runnerId);
    return option ? extractI18nObject(option.label) : runnerId;
  };

  // Default runner for a new target: LocalAgent when available.
  useEffect(() => {
    if (runnerOptions.some((o) => o.name === newRunner)) return;
    const preferred =
      runnerOptions.find((o) => /local-?agent/i.test(o.name)) ??
      runnerOptions[0];
    setNewRunner(preferred?.name ?? '');
  }, [runnerOptions, newRunner]);

  const candidates = useMemo(
    () =>
      pipelines
        .filter((p) => p.kind === targetKind)
        .filter((p) => {
          const q = query.trim().toLowerCase();
          return (
            !q ||
            p.name.toLowerCase().includes(q) ||
            (p.description ?? '').toLowerCase().includes(q)
          );
        }),
    [pipelines, targetKind, query],
  );
  const kindTotal = pipelines.filter((p) => p.kind === targetKind).length;

  useEffect(() => {
    setSelectedId(NEW_TARGET);
    setQuery('');
  }, [targetKind]);

  // Inspect the selected existing target: runner and current prompt.
  useEffect(() => {
    setTarget(null);
    setTargetError('');
    if (selectedId === NEW_TARGET || !schemaLoaded) return;
    let cancelled = false;
    setTargetLoading(true);
    httpClient
      .getAgent(selectedId)
      .then(({ agent }) => {
        if (cancelled) return;
        const config = (agent.config ?? {}) as Config;
        const { runnerId, params } = runnerSection(targetKind, config);
        const field = promptFieldNames(stageOf(runnerId))[0] ?? null;
        const value = field && params ? params[field] : undefined;
        setTarget({
          id: selectedId,
          config,
          runnerId,
          runnerLabel: runnerId ? runnerLabel(runnerId) : '',
          field,
          current: Array.isArray(value) ? value : [],
        });
        setMode('replace');
      })
      .catch((err) => {
        if (!cancelled)
          setTargetError(String((err as { msg?: string })?.msg || ''));
      })
      .finally(() => {
        if (!cancelled) setTargetLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId, schemaLoaded, targetKind]);

  // Keep the replacement warning and the current prompt above the action bar.
  useEffect(() => {
    if (!targetLoading && target?.id === selectedId) {
      currentPrompt.current?.scrollIntoView({ block: 'nearest' });
    }
  }, [selectedId, target, targetLoading]);

  const versions = useMemo(
    () => (prompt ? promptVersions(prompt) : []),
    [prompt],
  );
  const version = prompt
    ? versions.find((v) => v.language === chosenLanguage) ||
      pickPromptVersion(versions, i18n.language)
    : null;
  const messages = version?.messages ?? prompt?.messages ?? [];

  const currentText = (target?.current ?? [])
    .map((m) => m.content || '')
    .join('\n')
    .trim();

  const isNew = selectedId === NEW_TARGET;
  const selectedVisible =
    isNew || candidates.some((item) => item.id === selectedId);
  const canApply =
    !!prompt &&
    selectedVisible &&
    canManage &&
    !applying &&
    (isNew
      ? !!newName.trim() && !!newRunner
      : target?.id === selectedId && !!target.field && !targetLoading);

  async function applyToExisting(t0: LoadedTarget) {
    const field = t0.field as string;
    const config = t0.config;
    const params: Config = {
      ...(runnerSection(targetKind, config).params ??
        getDefaultValues(stageOf(t0.runnerId)?.config ?? [])),
    };
    params[field] = mergePromptMessages(t0.current, messages, mode);
    await httpClient.updateAgent(t0.id, {
      config: withRunnerParams(targetKind, config, t0.runnerId, params),
    });
    return t0.id;
  }

  async function createWithPrompt() {
    const name = newName.trim();
    const stage = stageOf(newRunner);
    const field = promptFieldNames(stage)[0];
    if (targetKind === 'pipeline') {
      const { uuid } = await httpClient.createAgent({
        kind: 'pipeline',
        name,
        description: '',
        emoji: '⚙️',
        runner_id: newRunner,
      });
      const { agent } = await httpClient.getAgent(uuid);
      const config = (agent.config ?? {}) as Config;
      const params: Config = {
        ...(runnerSection('pipeline', config).params ??
          getDefaultValues(stage?.config ?? [])),
        [field]: messages,
      };
      await httpClient.updateAgent(uuid, {
        config: withRunnerParams('pipeline', config, newRunner, params),
      });
      return uuid;
    }
    const params = {
      ...getDefaultValues(stage?.config ?? []),
      [field]: messages,
    };
    const { uuid } = await httpClient.createAgent({
      kind: 'agent',
      name,
      description: '',
      emoji: '🤖',
      component_ref: newRunner,
      config: {
        runner: { id: newRunner },
        runner_config: { [newRunner]: params },
        ...(newRunner.startsWith('plugin:')
          ? { allowed_workspace_operations: [] }
          : {}),
      },
    });
    return uuid;
  }

  async function handleApply() {
    if (!prompt || !canApply) return;
    setApplying(true);
    try {
      const id = isNew
        ? await createWithPrompt()
        : await applyToExisting(target as LoadedTarget);
      void httpClient
        .trackLibraryPromptUse(prompt.author, prompt.name, prompt.kind)
        .catch(() => undefined);
      await refreshPipelines();
      toast.success(t('usePrompt.applied'));
      navigate(`/home/agents?id=${encodeURIComponent(id)}`, { replace: true });
    } catch (err) {
      toast.error(
        t('usePrompt.applyFailed') +
          String((err as { msg?: string })?.msg || ''),
      );
    } finally {
      setApplying(false);
    }
  }

  // ---------------- render ----------------

  if (!ref || loadError !== null) {
    return (
      <TemplateImportError
        title={ref ? t('usePrompt.loadFailed') : t('usePrompt.invalidLink')}
        description={
          ref
            ? loadError || t('common.loadFailedHint')
            : t('usePrompt.invalidLinkHint')
        }
        onRetry={ref ? () => setAttempt((n) => n + 1) : undefined}
      />
    );
  }

  if (!prompt) {
    return (
      <div className="flex h-full items-center justify-center">
        <Loader2 className="size-6 animate-spin text-muted-foreground" />
      </div>
    );
  }

  const label = extractI18nObject(prompt.label) || prompt.name;
  const KindIcon = prompt.kind === 'agent' ? Bot : MessagesSquare;
  const targetLabel =
    targetKind === 'pipeline'
      ? t('usePrompt.targetPipeline')
      : t('usePrompt.targetAgent');
  const mismatch =
    (prompt.kind === 'agent' ? 'agent' : 'pipeline') !== targetKind;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto w-full max-w-3xl space-y-5 px-2 py-4 sm:px-6 sm:py-6">
          {/* Prompt */}
          <section className="rounded-xl border bg-card">
            <div className="flex items-start gap-3 p-4 sm:gap-4 sm:p-5">
              <div
                className={cn(
                  'flex size-11 shrink-0 items-center justify-center rounded-lg sm:size-12',
                  prompt.kind === 'agent'
                    ? 'bg-violet-50 text-violet-600 dark:bg-violet-950/40 dark:text-violet-300'
                    : 'bg-sky-50 text-sky-600 dark:bg-sky-950/40 dark:text-sky-300',
                )}
              >
                <KindIcon className="size-5 sm:size-6" />
              </div>
              <div className="min-w-0 flex-1">
                <div className="text-xs text-muted-foreground wrap-anywhere">
                  {t('usePrompt.fromSpace')} · @{prompt.author} · v
                  {prompt.version}
                </div>
                <h1 className="mt-0.5 break-words text-lg font-semibold sm:text-xl">
                  {label}
                </h1>
                {extractI18nObject(prompt.description) && (
                  <p className="mt-1 text-sm text-muted-foreground wrap-anywhere">
                    {extractI18nObject(prompt.description)}
                  </p>
                )}
                <div className="mt-2 flex flex-wrap items-center gap-1.5">
                  <Badge variant="outline" className="font-normal">
                    {prompt.kind === 'agent'
                      ? t('promptLibrary.kindAgent')
                      : t('promptLibrary.kindMessaging')}
                  </Badge>
                  {(prompt.tags ?? []).map((tag) => (
                    <Badge
                      key={tag}
                      variant="secondary"
                      className="max-w-full whitespace-normal wrap-anywhere font-normal"
                    >
                      #{tag}
                    </Badge>
                  ))}
                </div>
              </div>
            </div>
            <Collapsible open={previewOpen} onOpenChange={setPreviewOpen}>
              <div className="flex items-center justify-between gap-2 border-t px-4 py-2 sm:px-5">
                <CollapsibleTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="-ml-2 gap-1 text-muted-foreground"
                  >
                    <ChevronDown
                      className={cn(
                        'size-4 transition-transform',
                        previewOpen && 'rotate-180',
                      )}
                    />
                    {previewOpen
                      ? t('usePrompt.hideContent')
                      : t('usePrompt.showContent')}
                  </Button>
                </CollapsibleTrigger>
                {versions.length > 1 && version && (
                  <Select
                    value={version.language}
                    onValueChange={setChosenLanguage}
                  >
                    <SelectTrigger
                      size="sm"
                      className="h-7 w-auto gap-1.5 text-xs"
                    >
                      <Languages className="size-3.5 text-muted-foreground" />
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent align="end">
                      {versions.map((v) => (
                        <SelectItem
                          key={v.language}
                          value={v.language}
                          className="text-xs"
                        >
                          {v.language === 'und'
                            ? t('promptLibrary.originalLanguage')
                            : promptLanguageName(v.language)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
              </div>
              <CollapsibleContent>
                <div className="max-h-80 space-y-2 overflow-y-auto px-4 pb-4 sm:px-5">
                  {messages.map((m, i) => (
                    <div key={i} className="rounded-md bg-muted/40 p-3">
                      {messages.length > 1 && (
                        <div className="mb-1 text-[11px] font-medium uppercase text-muted-foreground">
                          {m.role}
                        </div>
                      )}
                      <div className="whitespace-pre-wrap break-words text-sm leading-relaxed">
                        {highlight(m.content)}
                      </div>
                    </div>
                  ))}
                </div>
              </CollapsibleContent>
            </Collapsible>
          </section>

          {!canManage ? (
            <Alert>
              <AlertTriangle />
              <AlertTitle>{t('usePrompt.noPermission')}</AlertTitle>
              <AlertDescription>
                {t('usePrompt.noPermissionHint')}
              </AlertDescription>
            </Alert>
          ) : (
            <section className="space-y-4">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <h2 className="text-base font-medium">
                    {t('usePrompt.applyTo')}
                  </h2>
                  <p className="text-sm text-muted-foreground">
                    {t('usePrompt.applyToHint')}
                  </p>
                </div>
                <ToggleGroup
                  type="single"
                  variant="outline"
                  value={targetKind}
                  onValueChange={(v) => v && setTargetKind(v as TargetKind)}
                  className="w-full sm:w-auto"
                >
                  <ToggleGroupItem
                    value="pipeline"
                    className="flex-1 gap-1.5 px-3 sm:flex-none"
                  >
                    <Workflow className="size-4" />
                    {t('usePrompt.targetPipeline')}
                  </ToggleGroupItem>
                  <ToggleGroupItem
                    value="agent"
                    className="flex-1 gap-1.5 px-3 sm:flex-none"
                  >
                    <Bot className="size-4" />
                    {t('usePrompt.targetAgent')}
                  </ToggleGroupItem>
                </ToggleGroup>
              </div>

              {mismatch && (
                <div className="rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-800 dark:bg-amber-900/30 dark:text-amber-200">
                  {t('usePrompt.kindMismatch', { target: targetLabel })}
                </div>
              )}

              <div className="overflow-hidden rounded-xl border">
                {kindTotal > 6 && (
                  <div className="relative border-b">
                    <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
                    <Input
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      aria-label={t('usePrompt.search', {
                        target: targetLabel,
                      })}
                      placeholder={t('usePrompt.search', {
                        target: targetLabel,
                      })}
                      className="h-10 rounded-none border-0 pl-9 shadow-none focus-visible:ring-0"
                    />
                  </div>
                )}
                <div
                  role="radiogroup"
                  aria-label={t('usePrompt.applyTo')}
                  className="max-h-[22rem] overflow-y-auto"
                >
                  <TargetRow
                    selected={isNew}
                    onSelect={() => setSelectedId(NEW_TARGET)}
                    media={
                      <div className="flex size-9 items-center justify-center rounded-lg border border-dashed text-muted-foreground">
                        <Plus className="size-4" />
                      </div>
                    }
                    title={t('usePrompt.createNew', { target: targetLabel })}
                    description={t('usePrompt.createNewHint')}
                  />
                  {candidates.map((p) => (
                    <TargetRow
                      key={p.id}
                      selected={selectedId === p.id}
                      onSelect={() => setSelectedId(p.id)}
                      media={
                        <div className="flex size-9 items-center justify-center rounded-lg bg-muted text-lg">
                          {p.emoji || (targetKind === 'agent' ? '🤖' : '⚙️')}
                        </div>
                      }
                      title={p.name}
                      description={p.description}
                    />
                  ))}
                  {kindTotal > 0 && candidates.length === 0 && (
                    <div className="px-4 py-6 text-center text-sm text-muted-foreground">
                      {t('usePrompt.noMatch')}
                    </div>
                  )}
                </div>
              </div>

              {/* Details for the chosen target */}
              {!selectedVisible ? null : isNew ? (
                <div className="grid gap-4 sm:grid-cols-2 sm:rounded-xl sm:border sm:bg-muted/20 sm:p-4">
                  <div className="space-y-1.5">
                    <Label htmlFor="use-prompt-name">
                      {t('usePrompt.name')}
                    </Label>
                    <Input
                      id="use-prompt-name"
                      value={newName}
                      onChange={(e) => setNewName(e.target.value)}
                      maxLength={64}
                    />
                  </div>
                  <div className="min-w-0 space-y-1.5">
                    <Label htmlFor="use-prompt-runner">
                      {t('usePrompt.runner')}
                    </Label>
                    {schemaLoaded && runnerOptions.length === 0 ? (
                      <p className="text-sm text-muted-foreground">
                        {t('usePrompt.noPromptRunner')}
                      </p>
                    ) : (
                      <Select value={newRunner} onValueChange={setNewRunner}>
                        <SelectTrigger
                          id="use-prompt-runner"
                          className="w-full"
                        >
                          <SelectValue
                            placeholder={t('usePrompt.runnerPlaceholder')}
                          />
                        </SelectTrigger>
                        <SelectContent>
                          {runnerOptions.map((o) => (
                            <SelectItem key={o.name} value={o.name}>
                              {extractI18nObject(o.label)}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    )}
                  </div>
                </div>
              ) : targetLoading || !schemaLoaded ? (
                <div className="flex items-center gap-2 rounded-xl border p-4 text-sm text-muted-foreground">
                  <Loader2 className="size-4 animate-spin" />
                  {t('usePrompt.inspecting')}
                </div>
              ) : targetError ? (
                <Alert variant="destructive">
                  <AlertTriangle />
                  <AlertTitle>{t('usePrompt.inspectFailed')}</AlertTitle>
                  <AlertDescription>{targetError}</AlertDescription>
                </Alert>
              ) : target && !target.field ? (
                <Alert>
                  <AlertTriangle />
                  <AlertTitle>{t('usePrompt.noPromptField')}</AlertTitle>
                  <AlertDescription>
                    {t('usePrompt.noPromptFieldHint', {
                      runner: target.runnerLabel || '—',
                    })}
                  </AlertDescription>
                </Alert>
              ) : target ? (
                <div
                  ref={currentPrompt}
                  className="scroll-mb-3 space-y-3 rounded-xl border bg-muted/20 p-4"
                >
                  <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                    <div className="text-sm text-muted-foreground">
                      {t('usePrompt.currentRunner', {
                        runner: target.runnerLabel,
                      })}
                    </div>
                    <ToggleGroup
                      type="single"
                      variant="outline"
                      size="sm"
                      value={mode}
                      onValueChange={(v) => v && setMode(v as PromptApplyMode)}
                      className="w-full sm:w-auto"
                    >
                      <ToggleGroupItem
                        value="replace"
                        className="flex-1 px-3 sm:flex-none"
                      >
                        {t('usePrompt.modeReplace')}
                      </ToggleGroupItem>
                      <ToggleGroupItem
                        value="append"
                        className="flex-1 px-3 sm:flex-none"
                      >
                        {t('usePrompt.modeAppend')}
                      </ToggleGroupItem>
                    </ToggleGroup>
                  </div>
                  {currentText ? (
                    <div className="space-y-1">
                      <div className="text-xs text-muted-foreground">
                        {mode === 'replace'
                          ? t('usePrompt.currentWillBeReplaced')
                          : t('usePrompt.currentWillBeKept')}
                      </div>
                      <div
                        className={cn(
                          'line-clamp-3 whitespace-pre-wrap break-words rounded-md border bg-background p-2.5 text-xs text-muted-foreground',
                          mode === 'replace' && 'line-through',
                        )}
                      >
                        {currentText}
                      </div>
                    </div>
                  ) : (
                    <div className="text-xs text-muted-foreground">
                      {t('usePrompt.currentEmpty')}
                    </div>
                  )}
                </div>
              ) : null}
            </section>
          )}
        </div>
      </div>

      {canManage && (
        <div className="border-t bg-background/95 backdrop-blur">
          <div className="mx-auto flex w-full max-w-3xl items-center gap-2 px-4 py-3 sm:px-6">
            <p className="mr-auto hidden min-w-0 truncate text-xs text-muted-foreground sm:block">
              {!selectedVisible
                ? t('usePrompt.applyToHint')
                : isNew
                  ? t('usePrompt.footerNew', { target: targetLabel })
                  : t('usePrompt.footerExisting')}
            </p>
            <Button
              type="button"
              variant="outline"
              className="h-auto min-h-10 min-w-0 flex-1 whitespace-normal sm:flex-none"
              onClick={() => navigate('/home/agents')}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              className="h-auto min-h-10 min-w-0 flex-1 whitespace-normal sm:flex-none"
              disabled={!canApply}
              onClick={() => void handleApply()}
            >
              {applying && <Loader2 className="size-4 animate-spin" />}
              {isNew ? t('usePrompt.createAndApply') : t('usePrompt.apply')}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

function TargetRow({
  selected,
  onSelect,
  media,
  title,
  description,
}: {
  selected: boolean;
  onSelect: () => void;
  media: ReactNode;
  title: string;
  description?: string;
}) {
  return (
    <Item
      size="sm"
      asChild
      className={cn(
        'cursor-pointer flex-nowrap rounded-none border-0 border-b border-border/60 px-4 py-3 last:border-b-0 hover:bg-muted/50 has-focus-visible:outline-2 has-focus-visible:-outline-offset-2 has-focus-visible:outline-ring',
        selected && 'bg-(--lb-selection) hover:bg-(--lb-selection)',
      )}
    >
      <label>
        <ItemMedia>{media}</ItemMedia>
        <ItemContent className="min-w-0 gap-0.5">
          <ItemTitle className="w-full min-w-0">
            <span className="truncate">{title}</span>
          </ItemTitle>
          {description && (
            <ItemDescription className="line-clamp-2 text-xs wrap-anywhere">
              {description}
            </ItemDescription>
          )}
        </ItemContent>
        <input
          type="radio"
          name="prompt-target"
          aria-label={title}
          className="size-4 shrink-0 cursor-pointer appearance-none rounded-full border border-muted-foreground/65 bg-(--lb-field) checked:border-(--lb-link) checked:bg-(--lb-link) checked:shadow-[inset_0_0_0_3px_var(--card)]"
          checked={selected}
          onChange={onSelect}
          onKeyDown={(event) => {
            if (event.key === 'Enter') onSelect();
          }}
        />
      </label>
    </Item>
  );
}
