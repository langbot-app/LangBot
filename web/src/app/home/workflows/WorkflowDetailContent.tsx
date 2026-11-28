import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  Copy,
  Download,
  Ellipsis,
  FlaskConical,
  Info,
  PanelRightClose,
  Trash2,
  Upload,
  Workflow as WorkflowIcon,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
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
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import type {
  ApiRespWorkflowTest,
  Workflow,
  WorkflowGraph,
  WorkflowIssue,
  WorkflowStepRun,
  WorkflowTrigger,
} from '@/app/infra/entities/api';
import { EditorContext, type EditorResources } from './editor/EditorContext';
import StepCanvas from './editor/StepCanvas';
import StepPanel from './editor/StepPanel';
import TestRunPanel from './editor/TestRunPanel';
import TemplateChooser from './editor/TemplateChooser';
import RunHistory from './history/RunHistory';
import { parseIssue } from './lib/issues';

const EMPTY_RESOURCES: EditorResources = {
  models: [],
  ttsModels: [],
  asrModels: [],
  knowledgeBases: [],
  processors: [],
  workflows: [],
  bots: [],
  adapters: {},
  platformTools: [],
  availableTypes: null,
};

function snapshot(value: {
  graph: WorkflowGraph;
  triggers?: WorkflowTrigger[];
  timezone?: string;
}) {
  return JSON.stringify([
    value.graph,
    value.triggers ?? [{ type: 'message' }],
    value.timezone || 'UTC',
  ]);
}

function errorText(error: unknown) {
  return (
    (error as { msg?: string })?.msg ??
    (error as Error)?.message ??
    String(error)
  );
}

const TEST_OPEN_KEY = 'langbot_workflow_test_open';

export default function WorkflowDetailContent({ id }: { id: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const workspace = useCurrentWorkspace();
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const canRun = workspace?.permissions.includes('runtime.operate') ?? false;
  const { refreshPipelines, setDetailEntityName } = useSidebarData();

  const [workflow, setWorkflow] = useState<Workflow | null>(null);
  const [graph, setGraphState] = useState<WorkflowGraph | null>(null);
  const [saved, setSaved] = useState('');
  const [triggers, setTriggersState] = useState<WorkflowTrigger[]>([]);
  const [timezone, setTimezone] = useState('UTC');
  const [issues, setIssues] = useState<WorkflowIssue[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  // Templates are offered on an empty workflow until the user picks one or starts blank.
  const [templatesDismissed, setTemplatesDismissed] = useState(false);
  // The test run is docked next to the canvas and stays collapsed until asked for.
  const [testOpen, setTestOpenState] = useState(
    () => localStorage.getItem(TEST_OPEN_KEY) === '1',
  );
  const setTestOpen = (open: boolean) => {
    setTestOpenState(open);
    localStorage.setItem(TEST_OPEN_KEY, open ? '1' : '0');
  };
  const [lastRun, setLastRun] = useState<Record<string, WorkflowStepRun>>({});
  const [resources, setResources] = useState(EMPTY_RESOURCES);
  const [saving, setSaving] = useState(false);
  const [basicInfoOpen, setBasicInfoOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const importInput = useRef<HTMLInputElement>(null);

  const load = useCallback(async () => {
    try {
      const response = await backendClient.getWorkflow(id);
      setWorkflow(response.workflow);
      setGraphState(response.workflow.graph);
      setTriggersState(response.workflow.triggers ?? [{ type: 'message' }]);
      setTimezone(response.workflow.timezone || 'UTC');
      setSaved(snapshot(response.workflow));
      setIssues(response.issues ?? []);
    } catch (error) {
      toast.error(`${t('workflows.loadError')} ${errorText(error)}`);
    }
  }, [id, t]);

  useEffect(() => {
    setWorkflow(null);
    setTemplatesDismissed(false);
    setGraphState(null);
    setSelected(null);
    setLastRun({});
    void load();
  }, [load]);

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
    ]).then(
      ([models, agents, workflows, bots, types, tts, asr, bases, adapters]) => {
        if (!alive) return;
        setResources({
          models: models.status === 'fulfilled' ? models.value.models : [],
          ttsModels: tts.status === 'fulfilled' ? tts.value.models : [],
          asrModels: asr.status === 'fulfilled' ? asr.value.models : [],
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
                      apis: adapter.spec.supported_apis ?? [],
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
          availableTypes:
            types.status === 'fulfilled'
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

  const dirty =
    graph !== null && snapshot({ graph, triggers, timezone }) !== saved;
  const setTriggers = useCallback(
    (update: (current: WorkflowTrigger[]) => WorkflowTrigger[]) =>
      setTriggersState((current) => update(current)),
    [],
  );

  const setGraph = useCallback(
    (update: (current: WorkflowGraph) => WorkflowGraph) =>
      setGraphState((current) => (current ? update(current) : current)),
    [],
  );

  const save = async () => {
    if (!graph || saving) return;
    setSaving(true);
    try {
      const response = await backendClient.updateWorkflow(id, {
        graph,
        triggers,
        timezone,
      });
      setWorkflow(response.workflow);
      setTriggersState(response.workflow.triggers ?? triggers);
      setSaved(snapshot(response.workflow));
      setGraphState(response.workflow.graph);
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
      toast.error(`${t('workflows.saveError')}${errorText(error)}`);
    } finally {
      setSaving(false);
    }
  };

  const saveBasicInfo = async (values: EntityBasicInfoValues) => {
    const response = await backendClient.updateWorkflow(id, {
      name: values.name,
      description: values.description,
      emoji: values.emoji,
    });
    setWorkflow(response.workflow);
    refreshPipelines();
  };

  const exportWorkflow = () => {
    if (!workflow || !graph) return;
    const blob = new Blob(
      [
        JSON.stringify(
          {
            name: workflow.name,
            description: workflow.description ?? '',
            emoji: workflow.emoji ?? '',
            graph,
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
      setGraphState(next);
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
        select: setSelected,
        issues,
        lastRun,
        resources,
        readOnly: !canManage,
        triggers,
        setTriggers,
        timezone,
        setTimezone,
      },
    [
      id,
      graph,
      setGraph,
      selected,
      issues,
      lastRun,
      resources,
      canManage,
      triggers,
      setTriggers,
      timezone,
    ],
  );

  if (!workflow || !editor) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
        {t('common.loading')}
      </div>
    );
  }

  return (
    <EditorContext.Provider value={editor}>
      <ProcessorDetailWorkbench
        key={id}
        title={`${workflow.emoji || '🧭'} ${workflow.name}`}
        titleBadge={
          <Badge
            variant="outline"
            className="rounded-full text-muted-foreground"
          >
            {t('workflows.badge')}
          </Badge>
        }
        titleAction={
          canManage ? (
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
                    variant="outline"
                    size="icon"
                    aria-label={t('workflows.more')}
                  >
                    <Ellipsis className="size-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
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
                  <DropdownMenuItem onClick={() => void copyWorkflow()}>
                    <Copy className="size-4" />
                    {t('workflows.copy')}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
              <Button
                type="button"
                variant="destructive"
                onClick={() => setDeleteOpen(true)}
              >
                <Trash2 className="size-4" />
                {t('common.delete')}
              </Button>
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
        configIcon={<WorkflowIcon className="size-4" />}
        configActions={
          canRun && !testOpen ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setTestOpen(true)}
            >
              <FlaskConical className="size-4" />
              {t('workflows.test.title')}
            </Button>
          ) : undefined
        }
        configContent={
          <div className="-m-4 flex h-[calc(100%+2rem)] min-w-0">
            <form
              id="workflow-form"
              className="relative h-full min-w-0 flex-1 overflow-hidden"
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
              <StepCanvas />
              {canManage &&
                !templatesDismissed &&
                graph?.nodes.length === 1 && (
                  <div className="pointer-events-none absolute inset-x-0 top-52 z-10 flex justify-center">
                    <TemplateChooser
                      onDismiss={() => setTemplatesDismissed(true)}
                    />
                  </div>
                )}
              {selected && (
                <div className="absolute inset-y-0 right-0 z-20">
                  <StepPanel id={selected} />
                </div>
              )}
            </form>
            {canRun && testOpen && (
              <aside
                aria-label={t('workflows.test.title')}
                className="flex w-80 shrink-0 flex-col border-l bg-background"
              >
                <div className="flex h-11 shrink-0 items-center gap-1.5 border-b px-3 text-sm font-medium">
                  <FlaskConical className="size-4" />
                  <span className="truncate">{t('workflows.test.title')}</span>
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
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="ml-auto size-7 text-muted-foreground"
                    aria-label={t('workflows.test.collapse')}
                    onClick={() => setTestOpen(false)}
                  >
                    <PanelRightClose className="size-4" />
                  </Button>
                </div>
                <div className="min-h-0 flex-1">
                  <TestRunPanel
                    workflowId={id}
                    graph={graph!}
                    onResult={applyRun}
                  />
                </div>
              </aside>
            )}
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
            <AlertDialogAction onClick={() => void deleteWorkflow()}>
              {t('common.delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </EditorContext.Provider>
  );
}
