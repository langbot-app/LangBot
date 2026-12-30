import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useAssistantReady } from '../components/assistant/assistant-availability';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  Copy,
  Download,
  Ellipsis,
  FlaskConical,
  History,
  Info,
  Pencil,
  Settings2,
  SlidersHorizontal,
  Sparkles,
  Share2,
  Table2,
  Trash2,
  Upload,
} from 'lucide-react';
import { Button, buttonVariants } from '@/components/ui/button';
import { Toggle } from '@/components/ui/toggle';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import ProcessorDetailWorkbench from '@/app/home/components/processor-detail/ProcessorDetailWorkbench';
import EntityBasicInfoDialog, {
  type EntityBasicInfoValues,
} from '@/app/home/components/entity-basic-info/EntityBasicInfoDialog';
import EntityTitleEditButton from '@/app/home/components/entity-basic-info/EntityTitleEditButton';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { setSelectedStep } from '@/app/home/components/assistant/page-context';
import {
  clearDraft,
  dismissDraft,
  holdDraft,
  releaseDraft,
  useDraftWorking,
  useWorkflowDraft,
} from '@/app/home/components/assistant/workflow-draft';
import {
  askAssistant,
  onWorkflowSaved,
  stopAssistant,
} from '@/app/home/components/assistant/assistant-bridge';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import type {
  ApiRespWorkflowTest,
  Workflow,
  WorkflowGraph,
  WorkflowIssue,
  WorkflowStepRun,
} from '@/app/infra/entities/api';
import { EditorContext, EMPTY_RESOURCES } from './editor/EditorContext';
import FlowCanvas from './editor/FlowCanvas';
import SidePane from './editor/SidePane';
import WorkflowSettings from './editor/WorkflowSettings';
import StepPanel from './editor/StepPanel';
import TestRunPanel from './editor/TestRunPanel';
import TemplateChooser from './editor/TemplateChooser';
import RunHistory from './history/RunHistory';
import VersionsDialog from './history/VersionsDialog';
import DataTablesDialog from './tables/DataTablesDialog';
import ShareWorkflowDialog from './market/ShareWorkflowDialog';
import { parseIssue } from './lib/issues';
import { previewDraft } from './lib/draft';
import { normalize } from './lib/layout';
import DraftBoundary from './editor/DraftBoundary';
import AssistantOverlay from './editor/AssistantOverlay';
import DraftBanner from './editor/DraftBanner';
import { adapterApis } from './lib/platform';

function snapshot(value: { graph: WorkflowGraph; timezone?: string }) {
  return JSON.stringify([value.graph, value.timezone || 'UTC']);
}

/** Webhook addresses belong to one workflow; exports leave the secret out. */
function shareable(graph: WorkflowGraph): WorkflowGraph {
  return {
    ...graph,
    settings: graph.settings?.map((item) =>
      item.type === 'secret' ? { ...item, value: '' } : item,
    ),
    nodes: graph.nodes.map((node) => {
      if (node.type !== 'start') return node;
      const { secret: _secret, ...config } = node.config;
      return { ...node, config };
    }),
  };
}

const HISTORY = 60;
/** Typing in one step with pauses shorter than this undoes as one edit. */
const MERGE_MS = 700;

function errorText(error: unknown) {
  return (
    (error as { msg?: string })?.msg ??
    (error as Error)?.message ??
    String(error)
  );
}

const TEST_OPEN_KEY = 'langbot_workflow_test_open';
const DETAILS_WIDTH_KEY = 'langbot_workflow_details_width';
const DETAILS_WIDTH = 400;
const MIN_DETAILS = 320;
const MAX_DETAILS = 720;
const TEST_WIDTH = 320;
/** The canvas keeps at least this much beside the panes. */
const MIN_CANVAS = 320;

/** Too narrow to show both panes beside a usable canvas. */
const isNarrow = (layout: HTMLElement | null) =>
  Boolean(
    layout && layout.clientWidth < DETAILS_WIDTH + TEST_WIDTH + MIN_CANVAS,
  );

function HeaderTip({
  label,
  children,
}: {
  label: string;
  children: ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex">{children}</span>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  );
}

function PaneButton({
  open,
  onToggle,
  icon,
  label,
  showLabel,
}: {
  open: boolean;
  onToggle: (open: boolean) => void;
  icon: ReactNode;
  label: string;
  showLabel?: boolean;
}) {
  return (
    <HeaderTip label={label}>
      <Toggle
        variant={showLabel ? 'outline' : 'default'}
        size="sm"
        className="max-md:min-w-8 max-md:px-1.5 data-[state=on]:bg-(--lb-selection) data-[state=on]:text-(--lb-link)"
        pressed={open}
        onPressedChange={onToggle}
        aria-label={label}
      >
        {icon}
        {showLabel && <span className="@max-5xl/header:hidden">{label}</span>}
      </Toggle>
    </HeaderTip>
  );
}

export default function WorkflowDetailContent({ id }: { id: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const workspace = useCurrentWorkspace();
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const canRun = workspace?.permissions.includes('runtime.operate') ?? false;
  const canAsk = useAssistantReady() && canRun && canManage;
  const { refreshPipelines, setDetailEntityName } = useSidebarData();

  const [workflow, setWorkflow] = useState<Workflow | null>(null);
  const [graph, setGraphState] = useState<WorkflowGraph | null>(null);
  const [saved, setSaved] = useState('');
  const graphRef = useRef<WorkflowGraph | null>(null);
  const history = useRef<{
    past: WorkflowGraph[];
    future: WorkflowGraph[];
    at: number;
    typing?: string;
  }>({ past: [], future: [], at: 0 });
  const [historySize, setHistorySize] = useState({ past: 0, future: 0 });
  const [timezone, setTimezone] = useState('UTC');
  const [issues, setIssues] = useState<WorkflowIssue[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  // Templates are offered on an empty workflow until the user picks one or starts blank.
  const [templatesDismissed, setTemplatesDismissed] = useState(false);
  // Panes beside the canvas, each toggled by its own button.
  const [testOpen, setTestOpen] = useState(
    () =>
      // On small screens the canvas comes first.
      window.innerWidth >= 1024 && localStorage.getItem(TEST_OPEN_KEY) === '1',
  );
  const [detailsOpen, setDetailsOpen] = useState(false);
  const layoutRef = useRef<HTMLDivElement>(null);
  // Phone layout whenever the editor itself is narrow, e.g. a tablet with the
  // sidebar open. Matches the @3xl container queries.
  const [box, setBox] = useState({
    compact: false,
    short: false,
    width: 0,
  });
  const [detailsWidth, setDetailsWidth] = useState(
    () => Number(localStorage.getItem(DETAILS_WIDTH_KEY)) || DETAILS_WIDTH,
  );
  const observeLayout = useCallback((element: HTMLDivElement | null) => {
    layoutRef.current = element;
    if (!element) return;
    const measure = () => {
      const compact = element.clientWidth < 768;
      const short = element.clientHeight < 320;
      setBox((current) =>
        current.compact === compact &&
        current.short === short &&
        current.width === element.clientWidth
          ? current
          : { compact, short, width: element.clientWidth },
      );
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => {
      observer.disconnect();
      layoutRef.current = null;
    };
  }, []);
  const compactRef = useRef(false);
  compactRef.current = box.compact;
  const toggleTest = useCallback((open: boolean) => {
    setTestOpen(open);
    if (!compactRef.current)
      localStorage.setItem(TEST_OPEN_KEY, open ? '1' : '0');
    if (open && isNarrow(layoutRef.current)) setDetailsOpen(false);
  }, []);
  const widest = Math.max(
    MIN_DETAILS,
    Math.min(MAX_DETAILS, box.width - MIN_CANVAS - (testOpen ? TEST_WIDTH : 0)),
  );
  const resizeDetails = (width: number) => {
    const next = Math.round(Math.min(widest, Math.max(MIN_DETAILS, width)));
    setDetailsWidth(next);
    localStorage.setItem(DETAILS_WIDTH_KEY, String(next));
  };
  const openTest = useCallback(() => toggleTest(true), [toggleTest]);
  const toggleDetails = useCallback((open: boolean) => {
    setDetailsOpen(open);
    if (open && isNarrow(layoutRef.current)) setTestOpen(false);
  }, []);
  const select = useCallback(
    (id: string | null) => {
      setSelected(id);
      if (id) toggleDetails(true);
    },
    [toggleDetails],
  );
  const [lastRun, setLastRun] = useState<Record<string, WorkflowStepRun>>({});
  const [resources, setResources] = useState(EMPTY_RESOURCES);
  const [saving, setSaving] = useState(false);
  const [basicInfoOpen, setBasicInfoOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [versionsOpen, setVersionsOpen] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);
  const [tablesOpen, setTablesOpen] = useState(false);
  const importInput = useRef<HTMLInputElement>(null);

  const replaceGraph = useCallback((next: WorkflowGraph | null) => {
    graphRef.current = next;
    history.current = { past: [], future: [], at: 0 };
    setHistorySize({ past: 0, future: 0 });
    setGraphState(next);
  }, []);

  const load = useCallback(async () => {
    try {
      const response = await backendClient.getWorkflow(id);
      setWorkflow(response.workflow);
      const loaded = normalize(response.workflow.graph);
      replaceGraph(loaded);
      setTimezone(response.workflow.timezone || 'UTC');
      setSaved(
        snapshot({ graph: loaded, timezone: response.workflow.timezone }),
      );
      setIssues(response.issues ?? []);
    } catch (error) {
      toast.error(`${t('workflows.loadError')} ${errorText(error)}`);
    }
  }, [id, t, replaceGraph]);

  useEffect(() => {
    setWorkflow(null);
    setTemplatesDismissed(false);
    replaceGraph(null);
    setSelected(null);
    setLastRun({});
    void load();
  }, [load, replaceGraph]);

  useEffect(() => {
    let alive = true;
    void Promise.allSettled([
      backendClient.getProviderLLMModels(),
      backendClient.getAgents(),
      backendClient.getWorkflows(),
      backendClient.getBots(),
      backendClient.getWorkflowNodeTypes(),
      backendClient.getProviderTTSModels(),
      backendClient.getProviderASRModels(),
      backendClient.getKnowledgeBases(),
      backendClient.getAdapters(),
      backendClient.getAgentMetadata(),
    ]).then(
      ([
        models,
        agents,
        workflows,
        bots,
        types,
        tts,
        asr,
        bases,
        adapters,
        metadata,
      ]) => {
        if (!alive) return;
        setResources({
          models:
            models.status === 'fulfilled' ? (models.value.models ?? []) : [],
          ttsModels: tts.status === 'fulfilled' ? (tts.value.models ?? []) : [],
          asrModels: asr.status === 'fulfilled' ? (asr.value.models ?? []) : [],
          knowledgeBases: bases.status === 'fulfilled' ? bases.value.bases : [],
          processors: agents.status === 'fulfilled' ? agents.value.agents : [],
          workflows:
            workflows.status === 'fulfilled' ? workflows.value.workflows : [],
          bots:
            bots.status === 'fulfilled'
              ? bots.value.bots
                  .filter((bot) => bot.uuid)
                  .map((bot) => ({
                    uuid: bot.uuid!,
                    name: bot.name,
                    adapter: bot.adapter,
                  }))
              : [],
          adapters:
            adapters.status === 'fulfilled'
              ? Object.fromEntries(
                  adapters.value.adapters.map((adapter) => [
                    adapter.name,
                    {
                      label: extractI18nObject(adapter.label),
                      events: adapter.spec.supported_events ?? [],
                      apis: adapterApis(adapter.spec.supported_apis),
                      specific: (adapter.spec.platform_specific_apis ?? []).map(
                        (item) => ({
                          action: item.action,
                          description: item.description
                            ? extractI18nObject(item.description)
                            : undefined,
                        }),
                      ),
                    },
                  ]),
                )
              : {},
          platformTools:
            types.status === 'fulfilled'
              ? (types.value.platform_tools ?? [])
              : [],
          operations:
            types.status === 'fulfilled' ? (types.value.operations ?? []) : [],
          tools:
            metadata.status === 'fulfilled'
              ? (metadata.value.host_tools ?? [])
              : [],
          runners:
            metadata.status === 'fulfilled'
              ? (metadata.value.runner_config ?? null)
              : null,
          availableTypes:
            types.status === 'fulfilled' &&
            Array.isArray(types.value?.node_types)
              ? new Set(
                  types.value.node_types
                    .filter((item) => item.available !== false)
                    .map((item) => item.type),
                )
              : null,
        });
      },
    );
    return () => {
      alive = false;
    };
  }, [id]);

  useEffect(() => {
    if (workflow) setDetailEntityName(workflow.name);
    return () => setDetailEntityName(null);
  }, [workflow, setDetailEntityName]);

  const dirty = graph !== null && snapshot({ graph, timezone }) !== saved;

  const showGraph = useCallback((next: WorkflowGraph) => {
    graphRef.current = next;
    setGraphState(next);
    const { past, future } = history.current;
    setHistorySize({ past: past.length, future: future.length });
  }, []);

  const setGraph = useCallback(
    (update: (current: WorkflowGraph) => WorkflowGraph, typing?: string) => {
      const current = graphRef.current;
      if (!current) return;
      const next = update(current);
      if (next === current) return;
      const log = history.current;
      const now = Date.now();
      const merge =
        typing !== undefined &&
        typing === log.typing &&
        now - log.at < MERGE_MS;
      if (!merge) log.past = [...log.past, current].slice(-HISTORY);
      log.at = now;
      log.typing = typing;
      log.future = [];
      showGraph(next);
    },
    [showGraph],
  );

  const travel = useCallback(
    (from: 'past' | 'future', to: 'past' | 'future') => {
      const log = history.current;
      const current = graphRef.current;
      const next = log[from].at(-1);
      if (!current || !next) return;
      log[from] = log[from].slice(0, -1);
      log[to] = [...log[to], current];
      log.typing = undefined;
      showGraph(next);
      setSelected((id) =>
        id && next.nodes.some((node) => node.id === id) ? id : null,
      );
    },
    [showGraph],
  );
  const undo = useCallback(() => travel('past', 'future'), [travel]);
  const redo = useCallback(() => travel('future', 'past'), [travel]);

  const save = async () => {
    if (!graph || saving) return;
    setSaving(true);
    try {
      const response = await backendClient.updateWorkflow(
        id,
        {
          graph,
          timezone,
        },
        workflow?.config_revision,
      );
      setWorkflow(response.workflow);
      const stored = normalize(response.workflow.graph);
      setSaved(
        snapshot({ graph: stored, timezone: response.workflow.timezone }),
      );
      showGraph(stored);
      setIssues(response.issues ?? []);
      const errors = (response.issues ?? []).filter(
        (issue) => issue.severity === 'error',
      ).length;
      if (errors) {
        toast.warning(t('workflows.savedWithIssues', { count: errors }));
      } else {
        toast.success(t('workflows.saveSuccess'));
      }
      refreshPipelines();
    } catch (error) {
      toast.error(
        (error as { code?: string })?.code === 'config_conflict'
          ? t('plugins.configConflict')
          : `${t('workflows.saveError')}${errorText(error)}`,
      );
    } finally {
      setSaving(false);
    }
  };

  const saveBasicInfo = async (values: EntityBasicInfoValues) => {
    const response = await backendClient.updateWorkflow(
      id,
      {
        name: values.name,
        description: values.description,
        emoji: values.emoji,
      },
      workflow?.config_revision,
    );
    setWorkflow(response.workflow);
    refreshPipelines();
  };

  const askAi = () => {
    if (!workflow) return;
    if (dirty) toast.info(t('workflows.ai.saveFirst'));
    askAssistant(t('workflows.ai.request', { name: workflow.name }));
  };

  // After the saved graph has been rendered, so the old one never shows in between.
  const [replaced, setReplaced] = useState(0);
  // Fits the canvas without touching drafts, e.g. after a template is applied.
  const [refits, setRefits] = useState(0);
  const refit = useCallback(() => setRefits((count) => count + 1), []);
  useEffect(() => {
    releaseDraft();
    return releaseDraft;
  }, [replaced]);
  // The assistant saved this workflow: show it, unless that would lose edits made here.
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;
  useEffect(
    () =>
      onWorkflowSaved((uuid) => {
        if (uuid !== id) return;
        if (dirtyRef.current) {
          clearDraft();
          toast.warning(t('workflows.ai.changedElsewhere'));
        } else {
          // The draft stays until what was saved takes its place.
          holdDraft();
          void load().finally(() => {
            // What was built takes the whole canvas.
            setSelected(null);
            setDetailsOpen(false);
            setReplaced((count) => count + 1);
          });
          toast.success(t('workflows.ai.changed'));
        }
      }),
    [id, load, t],
  );

  useEffect(() => {
    setSelectedStep(id, selected);
    return () => setSelectedStep(id, null);
  }, [id, selected]);

  const draft = useWorkflowDraft(id);
  const locked = useDraftWorking(id);
  const stored = useMemo(
    () => (workflow ? normalize(workflow.graph) : null),
    [workflow],
  );
  const preview = useMemo(() => {
    if (!draft || !stored) return null;
    try {
      return previewDraft(stored, draft);
    } catch {
      // Half a draft may make no sense yet; the next piece may.
      return null;
    }
  }, [draft, stored]);

  const exportWorkflow = () => {
    if (!workflow || !graph) return;
    const blob = new Blob(
      [
        JSON.stringify(
          {
            name: workflow.name,
            description: workflow.description ?? '',
            emoji: workflow.emoji ?? '',
            graph: shareable(graph),
          },
          null,
          2,
        ),
      ],
      { type: 'application/json' },
    );
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${workflow.name || 'workflow'}.json`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const importWorkflow = async (file: File) => {
    try {
      const data = JSON.parse(await file.text());
      const next: WorkflowGraph = data.graph ?? data;
      if (!Array.isArray(next?.nodes) || !Array.isArray(next?.edges)) {
        throw new Error('invalid');
      }
      // An imported file cannot opt this Workspace into shared execution.
      const { share_sandbox: _removed, ...imported } = next;
      setGraph(() => normalize(imported));
      setSelected(null);
      toast.success(t('workflows.importSuccess'));
    } catch {
      toast.error(t('workflows.importError'));
    }
  };

  const copyWorkflow = async () => {
    try {
      const response = await backendClient.copyWorkflow(id);
      refreshPipelines();
      navigate(
        `/home/workflows?id=${encodeURIComponent(response.workflow.uuid)}`,
      );
      toast.success(t('workflows.copySuccess'));
    } catch (error) {
      toast.error(errorText(error));
    }
  };

  const deleteWorkflow = async () => {
    try {
      await backendClient.deleteWorkflow(id);
      refreshPipelines();
      navigate('/home/agents');
      toast.success(t('workflows.deleteSuccess'));
    } catch (error) {
      toast.error(`${t('workflows.deleteError')}${errorText(error)}`);
    }
  };

  const applyRun = (result: ApiRespWorkflowTest | null) => {
    const blocked = parseIssue(result?.error);
    if (blocked && !result?.steps?.length) {
      // The draft was rejected before running: mark the step on the canvas.
      setIssues((current) => [
        ...current.filter(
          (issue) =>
            !(issue.node_id === blocked.node_id && issue.code === blocked.code),
        ),
        blocked,
      ]);
    }
    setLastRun(
      Object.fromEntries(
        (result?.steps ?? []).map((step) => [step.node_id, step]),
      ),
    );
  };

  const errorCount = issues.filter(
    (issue) => issue.severity === 'error',
  ).length;
  const editor = useMemo(
    () =>
      graph && {
        workflowId: id,
        graph,
        setGraph,
        selected,
        select,
        detailsOpen,
        toggleDetails,
        openTest,
        issues,
        lastRun,
        resources,
        readOnly: !canManage,
        compact: box.compact,
        short: box.short,
        undo,
        redo,
        fitKey: replaced + refits,
        refit,
        canUndo: historySize.past > 0,
        canRedo: historySize.future > 0,
        timezone,
        setTimezone,
      },
    [
      id,
      graph,
      setGraph,
      selected,
      select,
      detailsOpen,
      toggleDetails,
      openTest,
      issues,
      lastRun,
      resources,
      canManage,
      box,
      undo,
      redo,
      historySize,
      replaced,
      refits,
      refit,
      timezone,
    ],
  );

  // A draft only covers the canvas: edits, undo and saving stay as they are below it.
  const shown = useMemo(
    () =>
      editor && preview
        ? {
            ...editor,
            graph: preview.graph,
            setGraph: () => {},
            selected: null,
            select: () => {},
            issues: [],
            lastRun: {},
            readOnly: true,
            preview: { ...preview, locked },
          }
        : editor,
    [editor, preview, locked],
  );

  if (!workflow || !editor || !shown) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
        {t('common.loading')}
      </div>
    );
  }

  return (
    <EditorContext.Provider value={editor}>
      <ProcessorDetailWorkbench
        canvas
        locked={locked}
        key={id}
        title={`${workflow.emoji || '🧭'} ${workflow.name}`}
        titleAction={
          canManage && !box.compact ? (
            <EntityTitleEditButton onClick={() => setBasicInfoOpen(true)} />
          ) : undefined
        }
        status={
          errorCount
            ? {
                label: t('workflows.issueCount', { count: errorCount }),
                description: t('workflows.issueCountHint'),
                tone: 'error',
              }
            : null
        }
        saveLabel={t('common.save')}
        saveFormId="workflow-form"
        canSave={canManage}
        isDirty={dirty}
        isSaving={saving}
        unsavedLabel={t('pipelines.unsavedChanges')}
        headerActions={
          canManage ? (
            <>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-8"
                    aria-label={t('workflows.more')}
                  >
                    <Ellipsis className="size-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  {box.compact && (
                    <>
                      <DropdownMenuItem onClick={() => setBasicInfoOpen(true)}>
                        <Pencil className="size-4" />
                        {t('common.editBasicInfo')}
                      </DropdownMenuItem>
                      <DropdownMenuItem onClick={() => setSettingsOpen(true)}>
                        <Settings2 className="size-4" />
                        {t('workflows.settings.title')}
                      </DropdownMenuItem>
                      {canAsk && (
                        <DropdownMenuItem onClick={askAi}>
                          <Sparkles className="size-4" />
                          {t('workflows.ai.edit')}
                        </DropdownMenuItem>
                      )}
                      <DropdownMenuSeparator />
                    </>
                  )}
                  <DropdownMenuItem onClick={() => setVersionsOpen(true)}>
                    <History className="size-4" />
                    {t('workflows.versions.title')}
                  </DropdownMenuItem>
                  <DropdownMenuItem onClick={() => setTablesOpen(true)}>
                    <Table2 className="size-4" />
                    {t('workflows.tables.title')}
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem
                    onClick={() => importInput.current?.click()}
                  >
                    <Upload className="size-4" />
                    {t('workflows.import')}
                  </DropdownMenuItem>
                  <DropdownMenuItem onClick={exportWorkflow}>
                    <Download className="size-4" />
                    {t('workflows.export')}
                  </DropdownMenuItem>
                  {canManage && (
                    <DropdownMenuItem
                      data-testid="workflow-share-space"
                      onClick={() => setShareOpen(true)}
                    >
                      <Share2 className="size-4" />
                      {t('workflows.market.share')}
                    </DropdownMenuItem>
                  )}
                  <DropdownMenuItem onClick={() => void copyWorkflow()}>
                    <Copy className="size-4" />
                    {t('workflows.copy')}
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem
                    variant="destructive"
                    onClick={() => setDeleteOpen(true)}
                  >
                    <Trash2 className="size-4" />
                    {t('common.delete')}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
              <input
                ref={importInput}
                type="file"
                accept="application/json,.json"
                className="hidden"
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (file) void importWorkflow(file);
                  event.target.value = '';
                }}
              />
            </>
          ) : undefined
        }
        configTitle={t('workflows.editor')}
        configActions={
          <>
            {!box.compact && (
              <>
                {canAsk && (
                  <HeaderTip label={t('workflows.ai.edit')}>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="text-(--lb-link)"
                      data-testid="workflow-ask-ai"
                      aria-label={t('workflows.ai.edit')}
                      onClick={askAi}
                    >
                      <Sparkles className="size-4" />
                      <span className="@max-5xl/header:hidden">
                        {t('workflows.ai.edit')}
                      </span>
                    </Button>
                  </HeaderTip>
                )}
                <HeaderTip label={t('workflows.settings.title')}>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    aria-label={t('workflows.settings.title')}
                    onClick={() => setSettingsOpen(true)}
                  >
                    <Settings2 className="size-4" />
                    {(graph?.settings?.length ?? 0) > 0 && (
                      <span className="text-xs text-muted-foreground">
                        {graph!.settings!.length}
                      </span>
                    )}
                  </Button>
                </HeaderTip>
              </>
            )}
            <PaneButton
              open={detailsOpen}
              onToggle={toggleDetails}
              icon={<SlidersHorizontal className="size-4" />}
              label={t('workflows.form.details')}
            />
            {canRun && (
              <PaneButton
                open={testOpen}
                onToggle={toggleTest}
                icon={<FlaskConical className="size-4" />}
                label={t('workflows.test.title')}
                showLabel
              />
            )}
          </>
        }
        configContent={
          <div
            ref={observeLayout}
            className="@container/editor relative h-full min-w-0"
          >
            <div
              inert={locked}
              className="flex h-full min-w-0 @max-3xl/editor:flex-col"
            >
              <form
                id="workflow-form"
                className="relative flex min-h-0 min-w-0 flex-1 overflow-hidden @max-3xl/editor:flex-col @3xl/editor:h-full"
                onSubmit={(event) => {
                  event.preventDefault();
                  void save();
                }}
                onKeyDown={(event) => {
                  if (
                    event.key === 'Enter' &&
                    (event.target as HTMLElement).tagName === 'INPUT'
                  ) {
                    event.preventDefault();
                  }
                }}
              >
                <div className="relative min-h-0 min-w-0 flex-1 @3xl/editor:h-full">
                  <EditorContext.Provider value={shown}>
                    <DraftBoundary
                      active={Boolean(preview)}
                      onError={() => dismissDraft(id)}
                    >
                      <FlowCanvas />
                    </DraftBoundary>
                  </EditorContext.Provider>
                  {preview && !locked && (
                    <DraftBanner
                      steps={preview.changed.size}
                      done={preview.done}
                      dirty={dirty}
                      onClose={() => dismissDraft(id)}
                    />
                  )}
                  {canManage &&
                    !preview &&
                    !templatesDismissed &&
                    !(box.compact && (detailsOpen || testOpen)) &&
                    graph?.nodes.length === 1 && (
                      <div className="pointer-events-none absolute inset-x-0 top-15 bottom-16 z-20 flex items-center justify-center">
                        <TemplateChooser
                          onAskAi={canAsk ? askAi : undefined}
                          onDismiss={() => setTemplatesDismissed(true)}
                        />
                      </div>
                    )}
                </div>
                <SidePane
                  open={detailsOpen && !preview}
                  width={Math.min(detailsWidth, widest)}
                  onResize={resizeDetails}
                  label={t('workflows.form.details')}
                >
                  {selected ? (
                    <StepPanel id={selected} />
                  ) : (
                    <p className="p-6 text-center text-sm text-muted-foreground">
                      {t('workflows.form.selectStep')}
                    </p>
                  )}
                </SidePane>
              </form>
              {canRun && (
                <SidePane
                  open={testOpen && !preview}
                  width={TEST_WIDTH}
                  label={t('workflows.test.title')}
                >
                  <div className="flex h-full flex-col">
                    <div className="flex h-11 shrink-0 items-center gap-1.5 px-3 text-sm font-medium">
                      <FlaskConical className="size-4" />
                      <span className="truncate">
                        {t('workflows.test.title')}
                      </span>
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon"
                            className="size-6 text-muted-foreground"
                            aria-label={t('workflows.test.description')}
                          >
                            <Info className="size-3.5" />
                          </Button>
                        </TooltipTrigger>
                        <TooltipContent className="max-w-xs whitespace-normal">
                          {t('workflows.test.description')}
                        </TooltipContent>
                      </Tooltip>
                    </div>
                    <div className="min-h-0 flex-1">
                      <TestRunPanel
                        workflowId={id}
                        graph={graph!}
                        onResult={applyRun}
                      />
                    </div>
                  </div>
                </SidePane>
              )}
            </div>
            <AssistantOverlay
              active={locked}
              steps={preview?.changed.size ?? 0}
              checking={Boolean(preview?.done)}
              dirty={dirty}
              onStop={() => {
                // Never depends on the stop getting through.
                dismissDraft(id);
                stopAssistant();
              }}
            />
          </div>
        }
        monitoring={
          workspace?.permissions.includes('resource.view')
            ? {
                label: t('workflows.runsTab'),
                workbenchLabel: t('workflows.workbench'),
                content: <RunHistory key={id} workflowId={id} />,
              }
            : undefined
        }
      />
      <WorkflowSettings
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        canRun={canRun}
      />
      <VersionsDialog
        workflowId={id}
        revision={workflow?.config_revision}
        open={versionsOpen}
        onOpenChange={setVersionsOpen}
        dirty={dirty}
        canRestore={canManage}
        onRestored={() => void load()}
      />
      <DataTablesDialog open={tablesOpen} onOpenChange={setTablesOpen} />
      <ShareWorkflowDialog
        open={shareOpen}
        onOpenChange={setShareOpen}
        workflow={workflow}
        dirty={dirty}
      />
      <EntityBasicInfoDialog
        open={basicInfoOpen}
        onOpenChange={setBasicInfoOpen}
        values={{
          name: workflow.name,
          description: workflow.description ?? '',
          emoji: workflow.emoji || '🧭',
        }}
        defaultEmoji="🧭"
        onSave={saveBasicInfo}
      />
      <AlertDialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('common.confirmDelete')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('workflows.deleteConfirm', { name: workflow.name })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              className={buttonVariants({ variant: 'destructive' })}
              onClick={() => void deleteWorkflow()}
            >
              {t('common.delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </EditorContext.Provider>
  );
}
