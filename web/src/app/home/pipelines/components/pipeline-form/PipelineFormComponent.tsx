import { useDebugGuideTarget } from '@/app/home/components/processor-detail/use-debug-guide-target';
import { useSnapshotDirty } from '@/app/infra/hooks/useSnapshotDirty';
import GuidedTour, {
  type GuidedTourStep,
} from '@/app/home/components/guided-tour/GuidedTour';
import EntityLoadState from '@/components/EntityLoadState';
import ChatConfigEditor from './ChatConfigEditor';
import type { Control } from 'react-hook-form';
import { isCurrentPipelineConfig } from '../../pipeline-config-safety';
import { Alert, AlertDescription } from '@/components/ui/alert';
import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from 'react';
import { httpClient } from '@/app/infra/http/HttpClient';
import { systemInfo } from '@/app/infra/http';
import { GetPipelineResponseData, Pipeline } from '@/app/infra/entities/api';
import { PipelineConfigTab } from '@/app/infra/entities/pipeline';
import { getDefaultValues } from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import { withNewChatRunnerDefaults } from '@/app/home/pipelines/new-chat-runner-defaults';
import { Button } from '@/components/ui/button';
import { useForm, useWatch } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { Input } from '@/components/ui/input';
import EmojiPicker from '@/components/ui/emoji-picker';
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import { extractI18nObject } from '@/i18n/I18nProvider';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Trash2, Copy } from 'lucide-react';
import RunnerSelect from '@/app/home/agents/components/RunnerSelect';
import {
  getErrorMessage,
  readPendingRunnerInstall,
  resumePendingRunnerInstall,
  type InstalledRunner,
} from '@/app/home/agents/runner-marketplace';

interface PipelineFormComponentProps {
  pipelineId?: string;
  isEditMode: boolean;
  disableForm: boolean;
  showButtons?: boolean;
  /** The bot's reply tab edits only the AI section of this Chat. */
  replyOnly?: boolean;
  onRunnerAvailableChange?: (available: boolean) => void;
  onFinish: (previous?: string, next?: string, config?: object) => void;
  onNewPipelineCreated?: (pipelineId: string) => void;
  onDeletePipeline?: () => void;
  onCancel?: () => void;
  onDirtyChange?: (dirty: boolean) => void;
  onSavingChange?: (saving: boolean) => void;
  onLegacyPipeline?: (pipeline: Pipeline) => void;
  onSensitiveToolsChange?: (tools: string[]) => void;
  guideEnabled?: boolean;
  debugGuideEnabled?: boolean;
  monitoringGuideEnabled?: boolean;
}

export interface PipelineFormHandle {
  save: () => Promise<boolean>;
  advanceRevision: (previous?: string, next?: string) => void;
  syncBasicInfo: (values: {
    name: string;
    description: string;
    emoji?: string;
  }) => void;
}

const PipelineFormComponent = forwardRef<
  PipelineFormHandle,
  PipelineFormComponentProps
>(function PipelineFormComponent(
  {
    onFinish,
    onNewPipelineCreated,
    isEditMode,
    pipelineId,
    disableForm,
    replyOnly = false,
    onRunnerAvailableChange,
    showButtons = true,
    guideEnabled = false,
    debugGuideEnabled = false,
    monitoringGuideEnabled = false,
    onDeletePipeline,
    onCancel,
    onDirtyChange,
    onSavingChange,
    onLegacyPipeline,
    onSensitiveToolsChange,
  },
  ref,
) {
  const { t } = useTranslation();
  const debugTarget = useDebugGuideTarget(
    guideEnabled && debugGuideEnabled,
    '[data-guide="pipeline-form-debug"]',
  );
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [showCopyConfirm, setShowCopyConfirm] = useState(false);
  const [isDefaultPipeline, setIsDefaultPipeline] = useState<boolean>(false);
  const [isSaving, setIsSaving] = useState(false);
  const revision = useRef<string | undefined>(undefined);
  const pipelineFormElement = useRef<HTMLFormElement>(null);
  const isSavingRef = useRef(false);
  const legacyConfigRef = useRef(false);
  const [legacyConfig, setLegacyConfig] = useState(false);

  const formSchema = isEditMode
    ? z.object({
        basic: z.object({
          name: z.string().min(1, { message: t('pipelines.nameRequired') }),
          description: z.string().optional(),
          emoji: z.string().optional(),
        }),
        ai: z.record(z.string(), z.any()),
        speech: z.record(z.string(), z.any()).optional(),
        output: z.record(z.string(), z.any()),
      })
    : z.object({
        basic: z.object({
          name: z.string().min(1, { message: t('pipelines.nameRequired') }),
          description: z.string().optional(),
          emoji: z.string().optional(),
        }),
        ai: z.record(z.string(), z.any()).optional(),
        speech: z.record(z.string(), z.any()).optional(),
        output: z.record(z.string(), z.any()).optional(),
      });

  type FormValues = z.infer<typeof formSchema>;
  const guideSteps = useMemo<GuidedTourStep[]>(() => {
    const sections = ['ai', 'speech', 'output', 'extensions', 'basic'];
    return [
      ...sections.map((section) => ({
        id: section,
        target: `[data-guide="pipeline-section-${section}"]`,
        title: t(`guidedTour.pipeline.${section}.title`),
        description: t(`guidedTour.pipeline.${section}.description`),
      })),
      ...(debugGuideEnabled
        ? [
            {
              id: 'debug',
              target: debugTarget,
              title: t('guidedTour.pipeline.debug.title'),
              description: t('guidedTour.pipeline.debug.description'),
            },
          ]
        : []),
      ...(monitoringGuideEnabled
        ? [
            {
              id: 'monitoring',
              target: '[data-guide="pipeline-form-monitoring"]',
              title: t('guidedTour.pipeline.monitoring.title'),
              description: t('guidedTour.pipeline.monitoring.description'),
            },
          ]
        : []),
      {
        id: 'save',
        target: '[data-guide="pipeline-form-save"]',
        title: t('guidedTour.pipeline.save.title'),
        description: t('guidedTour.pipeline.save.description'),
      },
    ];
  }, [t, debugGuideEnabled, debugTarget, monitoringGuideEnabled]);
  const [aiConfigTabSchema, setAIConfigTabSchema] =
    useState<PipelineConfigTab>();
  const [speechConfigTabSchema, setSpeechConfigTabSchema] =
    useState<PipelineConfigTab>();
  const [outputConfigTabSchema, setOutputConfigTabSchema] =
    useState<PipelineConfigTab>();
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [metadataLoaded, setMetadataLoaded] = useState(false);
  const [pipelineLoaded, setPipelineLoaded] = useState(!isEditMode);

  const form = useForm<FormValues>({
    resolver: zodResolver(formSchema),
    defaultValues: {
      basic: {
        name: '',
        description: '',
        emoji: '⚙️',
      },
      ai: {},
      output: {},
    },
  });
  const runnerId = useWatch({
    control: form.control,
    compute: (values) => String(values.ai?.runner?.id ?? ''),
  });
  // A registered runner may have no settings stage. Its presence in the
  // selector, not the existence of a schema, determines trial availability.
  useEffect(() => {
    if (!onRunnerAvailableChange) return;
    const options = aiConfigTabSchema?.stages
      .find((stage) => stage.name === 'runner')
      ?.config.find((item) => item.name === 'id')?.options;
    onRunnerAvailableChange(
      pipelineLoaded &&
        metadataLoaded &&
        !!runnerId &&
        !!options?.some((option) => option.name === runnerId),
    );
  }, [
    aiConfigTabSchema,
    metadataLoaded,
    onRunnerAvailableChange,
    pipelineLoaded,
    runnerId,
  ]);
  const runnerInstallScope = `pipeline:${pipelineId || 'new'}`;
  const applyInstalledRunner = useCallback((installed: InstalledRunner) => {
    setAIConfigTabSchema(installed.configTab);
  }, []);
  const dynamicFormSystemContext = useMemo(
    () => ({
      pipeline_id: pipelineId,
      ...(replyOnly
        ? { edit_instructions: true }
        : { prompt_library_kind: 'messaging' }),
      // Cloud-only settings (e.g. the daily quota notice) use show_if on this.
      is_cloud: systemInfo.edition === 'cloud',
    }),
    [pipelineId, replyOnly],
  );

  // Track unsaved changes by comparing current form values against a saved snapshot
  const savedSnapshotRef = useRef<string>('');
  // Track which dynamic form stages have completed their initial mount emission.
  const initializedStagesRef = useRef<Set<string>>(new Set());
  const {
    isDirty: hasUnsavedChanges,
    dirtyRef: hasUnsavedChangesRef,
    refreshDirty,
  } = useSnapshotDirty(form, savedSnapshotRef, isEditMode);

  // Notify parent when dirty state changes
  useEffect(() => {
    onDirtyChange?.(hasUnsavedChanges);
  }, [hasUnsavedChanges, onDirtyChange]);

  useEffect(() => {
    let cancelled = false;
    setLoadFailed(false);
    setMetadataLoaded(false);
    setPipelineLoaded(!isEditMode);
    // get config schema from metadata
    httpClient
      .getGeneralPipelineMetadata()
      .then((resp) => {
        if (cancelled) return;
        for (const config of resp.configs) {
          if (config.name === 'ai') {
            setAIConfigTabSchema(config);
          } else if (config.name === 'speech') {
            setSpeechConfigTabSchema(config);
          } else if (config.name === 'output') {
            setOutputConfigTabSchema(config);
          }
        }
        setMetadataLoaded(true);
      })
      .catch(() => {
        if (!cancelled) setLoadFailed(true);
      });

    if (isEditMode) {
      httpClient
        .getPipeline(pipelineId || '')
        .then((resp: GetPipelineResponseData) => {
          if (cancelled) return;
          revision.current = resp.pipeline.config_revision;
          if (!isCurrentPipelineConfig(resp.pipeline.config)) {
            legacyConfigRef.current = true;
            setLegacyConfig(true);
            onLegacyPipeline?.(resp.pipeline);
            return;
          }
          setIsDefaultPipeline(resp.pipeline.is_default ?? false);

          const loadedValues = {
            basic: {
              name: resp.pipeline.name ?? '',
              description: resp.pipeline.description ?? '',
              emoji: resp.pipeline.emoji || '⚙️',
            },
            ai: resp.pipeline.config.ai,
            speech: resp.pipeline.config.speech,
            output: resp.pipeline.config.output,
          };
          form.reset(loadedValues);
          savedSnapshotRef.current = JSON.stringify(loadedValues);
          refreshDirty();
          initializedStagesRef.current.clear();
          setPipelineLoaded(true);
        })
        .catch(() => {
          if (!cancelled) setLoadFailed(true);
        });
    }
    return () => {
      cancelled = true;
    };
  }, [
    form,
    isEditMode,
    pipelineId,
    loadAttempt,
    onLegacyPipeline,
    refreshDirty,
  ]);

  useEffect(() => {
    if (
      disableForm ||
      !metadataLoaded ||
      !pipelineLoaded ||
      !readPendingRunnerInstall(runnerInstallScope)
    ) {
      return;
    }
    let cancelled = false;
    void resumePendingRunnerInstall(runnerInstallScope)
      .then((installed) => {
        if (cancelled || !installed) return;
        applyInstalledRunner(installed);
        toast.success(
          t('agents.runnerInstallSuccess', {
            runner: extractI18nObject(installed.runner.label),
          }),
        );
      })
      .catch((error) => {
        if (!cancelled) {
          toast.error(
            getErrorMessage(error) || t('wizard.aiEngine.installFailed'),
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, [
    applyInstalledRunner,
    disableForm,
    metadataLoaded,
    pipelineLoaded,
    runnerInstallScope,
    t,
  ]);

  useEffect(() => {
    if (!isEditMode) {
      form.reset({
        basic: {
          name: '',
          description: '',
          emoji: '⚙️',
        },
      });
    }
  }, [form, isEditMode]);

  function handleFormSubmit(values: FormValues) {
    if (isEditMode) {
      void handleModify(values);
    } else {
      handleCreate(values);
    }
  }

  function handleCreate(values: FormValues) {
    if (isSavingRef.current) return;
    const pipeline: Pipeline = {
      config: {},
      description: values.basic.description ?? '',
      name: values.basic.name,
      emoji: values.basic.emoji,
    };
    isSavingRef.current = true;
    setIsSaving(true);
    onSavingChange?.(true);
    httpClient
      .createPipeline(pipeline)
      .then((resp) => {
        onFinish();
        onNewPipelineCreated?.(resp.uuid);
        toast.success(t('pipelines.createSuccess'));
      })
      .catch((err) => {
        toast.error(t('pipelines.createError') + err.msg);
      })
      .finally(() => {
        isSavingRef.current = false;
        setIsSaving(false);
        onSavingChange?.(false);
      });
  }

  async function handleModify(values: FormValues): Promise<boolean> {
    // Imperative saves bypass native form submission validation. In particular,
    // never save an old structured value while its visible JSON draft is invalid.
    if (
      pipelineFormElement.current &&
      !pipelineFormElement.current.checkValidity()
    )
      return false;
    if (
      disableForm ||
      isSavingRef.current ||
      legacyConfigRef.current ||
      !pipelineLoaded
    )
      return false;
    const submittedSnapshot = JSON.stringify(values);
    const realConfig = {
      ai: values.ai,
      speech: values.speech,
      output: values.output,
    };

    const pipeline: Pipeline = {
      config: realConfig,
      // created_at: '',
      description: values.basic.description ?? '',
      // for_version: '',
      name: values.basic.name,
      emoji: values.basic.emoji,
      // stages: [],
      // updated_at: '',
      // uuid: pipelineId || '',
      // is_default: false,
    };
    isSavingRef.current = true;
    setIsSaving(true);
    onSavingChange?.(true);
    try {
      const previous = revision.current;
      const result = await httpClient.updatePipeline(
        pipelineId || '',
        replyOnly ? { config: { ai: values.ai } } : pipeline,
        previous,
      );
      revision.current = result?.revision ?? previous;
      savedSnapshotRef.current = submittedSnapshot;
      refreshDirty();
      onFinish(previous, result?.revision, realConfig);
      toast.success(t('pipelines.saveSuccess'));
      return true;
    } catch (err) {
      if ((err as { code?: string })?.code === 'config_conflict') {
        toast.error(t('plugins.configConflict'));
        return false;
      }
      const message =
        typeof err === 'object' && err && 'msg' in err
          ? String((err as { msg?: string }).msg || '')
          : '';
      toast.error(t('pipelines.saveError') + message);
      return false;
    } finally {
      isSavingRef.current = false;
      setIsSaving(false);
      onSavingChange?.(false);
    }
  }

  useImperativeHandle(ref, () => ({
    advanceRevision(previous, next) {
      if (revision.current === previous && next) revision.current = next;
    },
    syncBasicInfo(values) {
      form.setValue('basic', {
        ...form.getValues('basic'),
        name: values.name,
        description: values.description,
        emoji: values.emoji || '⚙️',
      });
      if (savedSnapshotRef.current) {
        const snapshot = JSON.parse(savedSnapshotRef.current) as FormValues;
        snapshot.basic = {
          ...snapshot.basic,
          name: values.name,
          description: values.description,
          emoji: values.emoji || '⚙️',
        };
        savedSnapshotRef.current = JSON.stringify(snapshot);
        refreshDirty();
      }
    },
    async save() {
      if (legacyConfigRef.current || !pipelineLoaded) return false;
      if (!hasUnsavedChangesRef.current) return true;
      if (isSavingRef.current || !isEditMode) return false;
      const valid = await form.trigger();
      if (!valid) return false;
      return handleModify(form.getValues());
    },
  }));

  // Called from DynamicFormComponent onSubmit callbacks.
  // On the first emission for a stage (mount-time default filling), the
  // snapshot is synchronously re-captured so that hasUnsavedChanges stays false.
  // However, if the form is already dirty (the user has made real changes),
  // we must NOT re-capture the snapshot — otherwise we would silently absorb
  // those real changes and flip hasUnsavedChanges back to false.
  function handleDynamicFormEmit(
    formName: keyof FormValues,
    stageName: string,
    values: object,
    fromEdit = false,
  ) {
    const wasDirty = hasUnsavedChangesRef.current;
    const stageKey = `${String(formName)}.${stageName}`;
    // A user edit is never a mount-time default fill, even if it is the
    // first value this stage reports.
    const isFirstEmission =
      !fromEdit &&
      !initializedStagesRef.current.has(stageKey) &&
      !(formName === 'output' && stageName === 'misc');

    const currentValues =
      (form.getValues(formName) as Record<string, unknown>) || {};
    const nextValues: Record<string, unknown> = {
      ...currentValues,
      [stageName]: values,
    };

    if (formName === 'ai' && stageName === 'runner') {
      const selectedRunner = (values as Record<string, unknown>).id;
      const runnerConfigs =
        currentValues.runner_config &&
        typeof currentValues.runner_config === 'object' &&
        !Array.isArray(currentValues.runner_config)
          ? (currentValues.runner_config as Record<string, unknown>)
          : {};

      if (
        typeof selectedRunner === 'string' &&
        selectedRunner &&
        !(selectedRunner in runnerConfigs)
      ) {
        const runnerStage = aiConfigTabSchema?.stages.find(
          (stage) => stage.name === selectedRunner,
        );
        if (runnerStage) {
          nextValues.runner_config = {
            ...runnerConfigs,
            [selectedRunner]: withNewChatRunnerDefaults(
              getDefaultValues(runnerStage.config),
              runnerStage.config,
            ),
          };
        }
      }
    }

    form.setValue(formName, nextValues);
    if (isFirstEmission) {
      initializedStagesRef.current.add(stageKey);
      // Only re-capture the snapshot when the form has no other pending
      // changes.  If the user already modified something (e.g. switched
      // runner), the snapshot must remain at the last-saved state so that
      // hasUnsavedChanges stays true.
      const currentSnapshot = JSON.stringify(form.getValues());
      if (savedSnapshotRef.current === '' || !wasDirty) {
        savedSnapshotRef.current = currentSnapshot;
        refreshDirty();
      }
    }
  }

  function handleRunnerConfigEmit(stageName: string, values: object) {
    const currentRunnerConfigs =
      (form.getValues('ai.runner_config') as Record<
        string,
        Record<string, unknown>
      >) || {};
    form.setValue('ai.runner_config', {
      ...currentRunnerConfigs,
      [stageName]: values,
    });
  }

  const handleDelete = () => {
    setShowDeleteConfirm(true);
  };

  const confirmDelete = () => {
    if (pipelineId) {
      httpClient
        .deletePipeline(pipelineId)
        .then(() => {
          onDeletePipeline?.();
          setShowDeleteConfirm(false);
          toast.success(t('pipelines.deleteSuccess'));
        })
        .catch((err) => {
          toast.error(t('pipelines.deleteError') + err.msg);
        });
    }
  };

  const handleCopy = () => {
    setShowCopyConfirm(true);
  };

  const confirmCopy = () => {
    if (pipelineId) {
      httpClient
        .copyPipeline(pipelineId)
        .then(() => {
          onFinish();
          toast.success(t('common.copySuccess'));
          setShowCopyConfirm(false);
          onCancel?.();
        })
        .catch((err) => {
          toast.error(t('pipelines.createError') + err.msg);
        });
    }
  };

  if (legacyConfig)
    return (
      <Alert>
        <AlertDescription>{t('pipelineMigration.legacyGate')}</AlertDescription>
      </Alert>
    );
  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!metadataLoaded || !pipelineLoaded) return <EntityLoadState />;

  return (
    <>
      <GuidedTour
        enabled={guideEnabled && isEditMode}
        storageKey="langbot_pipeline_setup_guide_v1"
        steps={guideSteps}
        testId="pipeline-setup-guide"
      />
      <div className="h-full p-0 flex flex-col">
        <Form {...form}>
          <form
            id="pipeline-form"
            ref={pipelineFormElement}
            onSubmit={(event) => {
              if (event.target === event.currentTarget)
                void form.handleSubmit(handleFormSubmit)(event);
            }}
            className="h-full flex flex-col flex-1 min-h-0 mb-2"
          >
            <div className="flex-1 flex min-h-0 flex-col">
              {/* Content panel */}
              <div className="flex-1 overflow-y-auto min-h-0">
                {!isEditMode && (
                  <div className="space-y-6">
                    <Card>
                      <CardHeader>
                        <CardTitle>
                          {isEditMode
                            ? t('common.management')
                            : t('pipelines.basicInfo')}
                        </CardTitle>
                        <CardDescription>
                          {isEditMode
                            ? t('pipelines.managementDescription')
                            : t('pipelines.basicInfoDescription')}
                        </CardDescription>
                      </CardHeader>
                      <CardContent className="space-y-4">
                        {!isEditMode && (
                          <>
                            <div className="flex gap-4 items-start">
                              <FormField
                                control={form.control}
                                name="basic.name"
                                render={({ field }) => (
                                  <FormItem className="flex-1">
                                    <FormLabel>
                                      {t('common.name')}
                                      <span className="text-destructive">
                                        *
                                      </span>
                                    </FormLabel>
                                    <FormControl>
                                      <Input
                                        {...field}
                                        value={field.value ?? ''}
                                      />
                                    </FormControl>
                                    <FormMessage />
                                  </FormItem>
                                )}
                              />
                              <FormField
                                control={form.control}
                                name="basic.emoji"
                                render={({ field }) => (
                                  <FormItem>
                                    <FormLabel>{t('common.icon')}</FormLabel>
                                    <FormControl>
                                      <EmojiPicker
                                        value={field.value}
                                        onChange={field.onChange}
                                      />
                                    </FormControl>
                                    <FormMessage />
                                  </FormItem>
                                )}
                              />
                            </div>

                            <FormField
                              control={form.control}
                              name="basic.description"
                              render={({ field }) => (
                                <FormItem>
                                  <FormLabel>
                                    {t('common.description')}
                                  </FormLabel>
                                  <FormControl>
                                    <Input
                                      {...field}
                                      value={field.value ?? ''}
                                    />
                                  </FormControl>
                                  <FormMessage />
                                </FormItem>
                              )}
                            />
                          </>
                        )}

                        {isEditMode && (
                          <div className="flex items-center justify-between py-4">
                            <div className="space-y-0.5">
                              <p className="text-sm font-medium">
                                {t('pipelines.copyPipelineAction')}
                              </p>
                              <p className="text-sm text-muted-foreground">
                                {t('pipelines.copyPipelineHint')}
                              </p>
                            </div>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              onClick={handleCopy}
                            >
                              <Copy className="size-4 mr-1.5" />
                              {t('common.copy')}
                            </Button>
                          </div>
                        )}
                      </CardContent>
                    </Card>

                    {/* Danger Zone (edit mode only) */}
                    {isEditMode && (
                      <Card className="border border-destructive/50">
                        <CardHeader>
                          <CardTitle className="text-destructive">
                            {t('pipelines.dangerZone')}
                          </CardTitle>
                          <CardDescription>
                            {t('pipelines.dangerZoneDescription')}
                          </CardDescription>
                        </CardHeader>
                        <CardContent>
                          <div className="flex items-center justify-between">
                            <div className="space-y-1">
                              <p className="text-sm font-medium">
                                {t('pipelines.deletePipelineAction')}
                              </p>
                              <p className="text-sm text-muted-foreground">
                                {isDefaultPipeline
                                  ? t('pipelines.defaultPipelineCannotDelete')
                                  : t('pipelines.deletePipelineHint')}
                              </p>
                            </div>
                            <Button
                              type="button"
                              variant="destructive"
                              size="sm"
                              disabled={isDefaultPipeline}
                              onClick={handleDelete}
                            >
                              <Trash2 className="size-4 mr-1.5" />
                              {t('common.delete')}
                            </Button>
                          </div>
                        </CardContent>
                      </Card>
                    )}
                  </div>
                )}

                {/* Edit mode: every setting on one page, by importance. */}
                {isEditMode && aiConfigTabSchema && pipelineId && (
                  <ChatConfigEditor
                    replyOnly={replyOnly}
                    control={form.control as unknown as Control}
                    getValues={(path) => form.getValues(path as never)}
                    aiTab={aiConfigTabSchema}
                    speechTab={speechConfigTabSchema}
                    outputTab={outputConfigTabSchema}
                    runnerId={runnerId}
                    onStage={(formName, stage, values, fromEdit) =>
                      handleDynamicFormEmit(formName, stage, values, fromEdit)
                    }
                    onRunnerConfig={handleRunnerConfigEmit}
                    renderRunnerSelect={({ config, field }) =>
                      config.name === 'id' ? (
                        <RunnerSelect
                          disabled={disableForm}
                          emptyLabel={
                            replyOnly && !disableForm
                              ? t('processorUx.browseEngines')
                              : undefined
                          }
                          options={config.options ?? []}
                          label={extractI18nObject(config.label)}
                          value={String(field.value ?? '')}
                          onValueChange={field.onChange}
                          installScope={runnerInstallScope}
                          onInstalled={applyInstalledRunner}
                        />
                      ) : undefined
                    }
                    systemContext={dynamicFormSystemContext}
                    pipelineId={pipelineId}
                    onSensitiveToolsChange={onSensitiveToolsChange}
                    onCopy={handleCopy}
                    onDelete={handleDelete}
                    isDefaultPipeline={isDefaultPipeline}
                  />
                )}
              </div>
            </div>
          </form>
          {/* Button bar pinned to bottom */}
          {showButtons && (
            <div className="flex justify-end items-center gap-2 pt-4 bg-background mb-0 sticky bottom-0 z-10">
              {isEditMode && hasUnsavedChanges && (
                <div className="text-amber-600 dark:text-amber-400 text-sm flex items-center gap-1.5 mr-auto">
                  <span className="inline-block w-1.5 h-1.5 rounded-full bg-amber-500" />
                  {t('pipelines.unsavedChanges')}
                </div>
              )}

              {isEditMode && !isDefaultPipeline && (
                <Button
                  type="button"
                  variant="destructive"
                  onClick={handleDelete}
                >
                  {t('common.delete')}
                </Button>
              )}

              {isEditMode && isDefaultPipeline && (
                <div className="text-muted-foreground text-sm h-full flex items-center mr-2">
                  {t('pipelines.defaultPipelineCannotDelete')}
                </div>
              )}

              {isEditMode && (
                <Button
                  type="button"
                  variant="default"
                  onClick={handleCopy}
                  className="bg-green-600 hover:bg-green-700 text-white"
                >
                  {t('common.copy')}
                </Button>
              )}

              <Button type="submit" form="pipeline-form" disabled={isSaving}>
                {isEditMode ? t('common.save') : t('common.submit')}
              </Button>
            </div>
          )}
        </Form>
      </div>

      {/* Delete confirmation dialog */}
      <Dialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('common.confirmDelete')}</DialogTitle>
          </DialogHeader>
          <div className="py-4">{t('pipelines.deleteConfirmation')}</div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowDeleteConfirm(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button variant="destructive" onClick={confirmDelete}>
              {t('common.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Copy confirmation dialog */}
      <Dialog open={showCopyConfirm} onOpenChange={setShowCopyConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('pipelines.copyConfirmTitle')}</DialogTitle>
          </DialogHeader>
          <div className="py-4">{t('pipelines.copyConfirmation')}</div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowCopyConfirm(false)}>
              {t('common.cancel')}
            </Button>
            <Button onClick={confirmCopy}>{t('common.confirm')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
});

export default PipelineFormComponent;
