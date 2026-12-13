import { ChevronRight } from 'lucide-react';
import EntityLoadState from '@/components/EntityLoadState';
import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useTranslation } from 'react-i18next';
import { Input } from '@/components/ui/input';
import EmojiPicker from '@/components/ui/emoji-picker';
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
  FormDescription,
} from '@/components/ui/form';
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { httpClient } from '@/app/infra/http/HttpClient';
import { Separator } from '@/components/ui/separator';
import { Switch } from '@/components/ui/switch';
import type {
  KnowledgeBase,
  KnowledgeEngine,
  VectorIndexStatus,
} from '@/app/infra/entities/api';
import { CustomApiError } from '@/app/infra/entities/common';
import { toast } from 'sonner';
import { extractI18nObject } from '@/i18n/I18nProvider';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';
import { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';
import {
  DynamicFormItemConfig,
  getDefaultValues,
  parseDynamicFormItemType,
} from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import { UUID } from 'uuidjs';
import KnowledgeEngineSelect from './KnowledgeEngineSelect';
import VectorIndexSettings, {
  type VectorChoice,
  updatingIndex,
} from './VectorIndexSettings';
import { useCurrentWorkspace } from '@/app/infra/http';
import GuidedTour, {
  GuidedTourStep,
} from '@/app/home/components/guided-tour/GuidedTour';

const KNOWLEDGE_ENGINE_MARKETPLACE_URL =
  'https://space.langbot.app/market?type=plugin&component=KnowledgeEngine';

const getFormSchema = (t: (key: string) => string) =>
  z.object({
    name: z.string().refine((name) => name.trim().length > 0, {
      message: t('knowledge.kbNameRequired'),
    }),
    description: z.string().optional(),
    emoji: z.string().optional(),
    ragEngineId: z
      .string()
      .min(1, { message: t('knowledge.knowledgeEngineRequired') }),
    retain_originals: z.boolean(),
  });

/**
 * Parse creation schema from Knowledge Engine to IDynamicFormItemSchema[]
 */
function parseCreationSchema(
  schemaItems: any | any[] | undefined,
): IDynamicFormItemSchema[] {
  if (!schemaItems) return [];
  const items = Array.isArray(schemaItems) ? schemaItems : schemaItems.schema;
  if (!items || !Array.isArray(items)) return [];

  return items.map(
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
      }),
  );
}

export default function KBForm({
  initKbId,
  onNewKbCreated,
  onKbUpdated,
  onDirtyChange,
  onSavingChange,
  guideEnabled = true,
  renderFrame = (content) => content,
}: {
  initKbId?: string;
  onNewKbCreated: (kbId: string) => void;
  onKbUpdated: (kbId: string) => void;
  onDirtyChange?: (dirty: boolean) => void;
  onSavingChange?: (saving: boolean) => void;
  guideEnabled?: boolean;
  renderFrame?: (content: ReactNode) => ReactNode;
}) {
  const { t } = useTranslation();
  const [ragEngines, setRagEngines] = useState<KnowledgeEngine[]>([]);
  const [selectedEngineId, setSelectedEngineId] = useState<string>('');
  const [configSettings, setConfigSettings] = useState<Record<string, unknown>>(
    {},
  );
  const [retrievalSettings, setRetrievalSettings] = useState<
    Record<string, unknown>
  >({});
  const [isEditing, setIsEditing] = useState(Boolean(initKbId));
  const [engineInitialized, setEngineInitialized] = useState(true);
  const [storedFullTextOnly, setStoredFullTextOnly] = useState(false);
  const workspaceUuid = useCurrentWorkspace()?.workspace.uuid;
  const [mode, setMode] = useState<KnowledgeBase['retrieval_mode']>();
  const [index, setIndex] = useState<VectorIndexStatus | null>(null);
  const [choice, setChoice] = useState<VectorChoice | null>(null);
  const [indexFailed, setIndexFailed] = useState(false);
  const [indexRefresh, setIndexRefresh] = useState(0);
  const indexStarted = useRef(false);
  const [vectorEnabled, setVectorEnabled] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [initialDataLoaded, setInitialDataLoaded] = useState(false);
  const [loading, setLoading] = useState(true);

  // Dirty tracking: snapshot of saved state for comparison
  const savedSnapshotRef = useRef<string>('');
  const savePending = useRef(false);
  const isInitializing = useRef(true);
  const loadVersion = useRef(0);
  const initialSettings = useRef(new Set<'config' | 'retrieval'>());
  const suppressNextAutoSelectRef = useRef(false);

  // Refs to store validation functions from dynamic forms
  const configValidateRef = useRef<(() => Promise<boolean>) | null>(null);
  const retrievalValidateRef = useRef<(() => Promise<boolean>) | null>(null);

  const formSchema = getFormSchema(t);

  const form = useForm<z.infer<typeof formSchema>>({
    resolver: zodResolver(formSchema),
    defaultValues: {
      name: '',
      description: '',
      emoji: '📚',
      ragEngineId: '',
      retain_originals: false,
    },
  });

  // Get selected engine details
  const selectedEngine = ragEngines.find(
    (e) => e.plugin_id === selectedEngineId,
  );
  const configFormItems = useMemo(
    () => parseCreationSchema(selectedEngine?.creation_schema),
    [selectedEngine?.creation_schema],
  );
  const isLangRAG = selectedEngineId === 'langbot-team/LangRAG';
  const locked = isEditing && engineInitialized;
  // Earlier LangRAG releases require an embedding model even for keyword queries.
  const canChooseVectors =
    !locked &&
    isLangRAG &&
    configFormItems.some(
      (item) => item.name === 'embedding_model_uuid' && item.required === false,
    );
  // Current LangRAG can initialize on creation. Other engines may still
  // need a draft before they can collect their required configuration.
  const showParameters = isEditing || canChooseVectors;
  const indexFields = useMemo(
    () =>
      isLangRAG
        ? configFormItems.filter((item) => item.name !== 'embedding_model_uuid')
        : configFormItems,
    [configFormItems, isLangRAG],
  );
  const modelFields = useMemo(
    () =>
      configFormItems
        .filter((item) => item.name === 'embedding_model_uuid')
        .map((item) => ({
          ...item,
          required: !locked || !!choice?.enabled,
          description: undefined,
        })),
    [configFormItems, locked, choice?.enabled],
  );
  const canTransition = Boolean(
    initKbId && engineInitialized && isLangRAG && mode && mode !== 'legacy',
  );
  const indexPending = updatingIndex(index);
  const notifyUpdated = useRef(onKbUpdated);
  notifyUpdated.current = onKbUpdated;
  useEffect(() => {
    setIndex(null);
    setIndexFailed(false);
    setChoice(null);
    indexStarted.current = false;
  }, [initKbId, workspaceUuid]);

  useEffect(() => {
    if (!canTransition || !initKbId || !workspaceUuid) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const result = await httpClient.getKnowledgeVectorIndex(initKbId!, {
          workspaceUuid,
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setIndex(result);
        setIndexFailed(false);
        if (updatingIndex(result)) {
          indexStarted.current = true;
          timer = setTimeout(poll, 700);
        } else if (indexStarted.current) {
          indexStarted.current = false;
          setLoadAttempt((n) => n + 1);
          notifyUpdated.current(initKbId!);
        }
      } catch {
        if (!controller.signal.aborted) {
          setIndexFailed(true);
          if (indexStarted.current) timer = setTimeout(poll, 2000);
        }
      }
    }
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [canTransition, initKbId, workspaceUuid, indexRefresh]);
  const fullTextOnly = canChooseVectors ? !vectorEnabled : storedFullTextOnly;
  const hideVectorFields =
    fullTextOnly || choice?.enabled === false || index?.status === 'disabling';
  const showModel =
    isLangRAG &&
    (isEditing || canChooseVectors) &&
    !hideVectorFields &&
    modelFields.length > 0;
  const tuningRef = useRef<HTMLDetailsElement>(null);

  const draftRef = useRef({
    config: configSettings,
    retrieval: retrievalSettings,
  });
  draftRef.current = { config: configSettings, retrieval: retrievalSettings };
  const lastDirtyRef = useRef(false);
  const refreshDirty = useCallback(() => {
    if (!savedSnapshotRef.current || isInitializing.current) return;
    const next =
      !engineInitialized ||
      choice !== null ||
      JSON.stringify({
        form: form.getValues(),
        ...draftRef.current,
      }) !== savedSnapshotRef.current;
    if (next !== lastDirtyRef.current) {
      lastDirtyRef.current = next;
      onDirtyChange?.(next);
    }
  }, [engineInitialized, form, onDirtyChange, choice]);
  useEffect(() => {
    refreshDirty();
    const subscription = form.watch(refreshDirty);
    return () => subscription.unsubscribe();
  }, [form, refreshDirty, configSettings, retrievalSettings]);

  function updateSettings(
    slot: 'config' | 'retrieval',
    values: Record<string, unknown>,
  ) {
    // The model selector and index fields share creation_settings.
    if (isLangRAG) values = { ...draftRef.current[slot], ...values };
    // Normalize only this form's initial emission. Never absorb another field's
    // edits or depend on a timer to decide when the user may start typing.
    if (initialSettings.current.delete(slot) && savedSnapshotRef.current) {
      const baseline = JSON.parse(savedSnapshotRef.current);
      baseline[slot] = values;
      savedSnapshotRef.current = JSON.stringify(baseline);
    }
    draftRef.current = { ...draftRef.current, [slot]: values };
    if (slot === 'config') setConfigSettings(values);
    else setRetrievalSettings(values);
  }

  useEffect(() => {
    const version = ++loadVersion.current;
    setInitialDataLoaded(false);
    setLoadFailed(false);
    loadRagEngines(version)
      .then(() => {
        if (version === loadVersion.current && initKbId)
          return loadKbConfig(initKbId, version);
      })
      .catch(() => {
        if (version === loadVersion.current) setLoadFailed(true);
      })
      .finally(() => {
        if (version === loadVersion.current) setInitialDataLoaded(true);
      });
    return () => {
      loadVersion.current += 1;
    };
  }, [initKbId, loadAttempt]);

  // Auto-select first engine when engines are loaded and no selection
  useEffect(() => {
    if (ragEngines.length > 0 && !selectedEngineId && !isEditing) {
      if (suppressNextAutoSelectRef.current) {
        suppressNextAutoSelectRef.current = false;
        return;
      }
      const firstEngine = ragEngines[0];
      setSelectedEngineId(firstEngine.plugin_id);
      form.setValue('ragEngineId', firstEngine.plugin_id);
      const formItems = parseCreationSchema(firstEngine.creation_schema);
      if (formItems.length > 0) {
        setConfigSettings(getDefaultValues(formItems));
      }
      const retrievalItems = parseCreationSchema(firstEngine.retrieval_schema);
      if (retrievalItems.length > 0) {
        setRetrievalSettings(getDefaultValues(retrievalItems));
      }
    }
  }, [ragEngines, selectedEngineId, isEditing]);

  const loadRagEngines = async (version: number) => {
    setLoading(true);
    try {
      const resp = await httpClient.getKnowledgeEngines();
      if (version === loadVersion.current) setRagEngines(resp.engines);
    } catch (err) {
      throw err;
    } finally {
      if (version === loadVersion.current) setLoading(false);
    }
  };

  const loadKbConfig = async (kbId: string, version: number) => {
    try {
      isInitializing.current = true;
      setIsEditing(true);

      const res = await httpClient.getKnowledgeBase(kbId);
      if (version !== loadVersion.current) return;
      const kb = res.base;

      const engineId = kb.knowledge_engine_plugin_id || '';
      setSelectedEngineId(engineId);

      const loadedForm = {
        name: kb.name,
        description: kb.description ?? '',
        emoji: kb.emoji || '📚',
        ragEngineId: engineId,
        retain_originals: kb.retain_originals ?? false,
      };
      form.reset(loadedForm);

      setConfigSettings(kb.creation_settings || {});
      setRetrievalSettings(kb.retrieval_settings || {});
      setEngineInitialized(kb.initialized !== false);
      setMode(kb.retrieval_mode);
      setStoredFullTextOnly(kb.retrieval_mode === 'full_text');
      setVectorEnabled(Boolean(kb.creation_settings?.embedding_model_uuid));

      draftRef.current = {
        config: kb.creation_settings || {},
        retrieval: kb.retrieval_settings || {},
      };
      savedSnapshotRef.current = JSON.stringify({
        form: loadedForm,
        ...draftRef.current,
      });
      initialSettings.current = new Set(['config', 'retrieval']);
      isInitializing.current = false;
      lastDirtyRef.current = kb.initialized === false;
      onDirtyChange?.(lastDirtyRef.current);
    } catch (err) {
      if (version === loadVersion.current) isInitializing.current = false;
      throw err;
    }
  };

  const handleEngineChange = useCallback(
    (engineId: string, installedEngine?: KnowledgeEngine) => {
      // Radix can emit an empty value while its native select mounts in a form.
      if (!engineId) return;
      initialSettings.current.clear();
      setVectorEnabled(false);
      setSelectedEngineId(engineId);
      form.setValue('ragEngineId', engineId, {
        shouldDirty: true,
        shouldTouch: true,
        shouldValidate: true,
      });
      form.clearErrors('ragEngineId');
      void form.trigger('ragEngineId');

      const engine =
        installedEngine ??
        ragEngines.find((candidate) => candidate.plugin_id === engineId);
      if (!engine) return;

      const formItems = parseCreationSchema(engine.creation_schema);
      setConfigSettings(
        formItems.length > 0 ? getDefaultValues(formItems) : {},
      );
      const retrievalItems = parseCreationSchema(engine.retrieval_schema);
      setRetrievalSettings(
        retrievalItems.length > 0 ? getDefaultValues(retrievalItems) : {},
      );
    },
    [form, ragEngines],
  );

  const handleEngineInstalled = useCallback((engine: KnowledgeEngine) => {
    suppressNextAutoSelectRef.current = true;
    setRagEngines((current) => [
      ...current.filter((item) => item.plugin_id !== engine.plugin_id),
      engine,
    ]);
  }, []);

  function toggleVectors(enabled: boolean) {
    setVectorEnabled(enabled);
    if (!enabled) {
      setConfigSettings((current) => ({
        ...current,
        embedding_model_uuid: '',
      }));
    }
    setRetrievalSettings((current) => ({
      ...current,
      search_type: enabled ? 'hybrid' : 'full_text',
    }));
  }

  async function applyVectorChoice(next: VectorChoice) {
    if (!initKbId || !workspaceUuid) return;
    const result = await httpClient.setKnowledgeVectorIndex(
      initKbId,
      next.enabled,
      next.model,
      { workspaceUuid },
    );
    setChoice(null);
    setIndex(result);
    indexStarted.current = true;
    setIndexRefresh((n) => n + 1);
  }

  const onSubmit = async (data: z.infer<typeof formSchema>) => {
    if (savePending.current || indexPending) return;
    savePending.current = true;
    onSavingChange?.(true);
    // Keep submit feedback clear of the settings dialog's footer.
    const feedback = { position: 'top-center' } as const;
    let settingsSaved = false;
    try {
      if (
        (showModel && !locked && !configSettings.embedding_model_uuid) ||
        (choice?.enabled && !choice.model)
      ) {
        toast.error(t('knowledge.embeddingModelRequired'), feedback);
        return;
      }
      if (
        showParameters &&
        indexFields.length > 0 &&
        configValidateRef.current &&
        !(await configValidateRef.current())
      ) {
        if (tuningRef.current) tuningRef.current.open = true;
        toast.error(t('knowledge.engineSettingsInvalid'), feedback);
        return;
      }
      if (
        showParameters &&
        retrievalFormItems.length > 0 &&
        retrievalValidateRef.current &&
        !(await retrievalValidateRef.current())
      ) {
        if (tuningRef.current) tuningRef.current.open = true;
        toast.error(t('knowledge.retrievalSettingsInvalid'), feedback);
        return;
      }

      const basicInfo = {
        name: data.name.trim(),
        description: (data.description ?? '').trim(),
        emoji: data.emoji || '📚',
      };
      const settings = {
        creation_settings: configSettings,
        retrieval_settings: fullTextOnly
          ? { ...retrievalSettings, search_type: 'full_text' }
          : retrievalSettings,
      };
      if (!initKbId) {
        const res = await httpClient.createKnowledgeBase({
          ...basicInfo,
          ...settings,
          knowledge_engine_plugin_id: selectedEngineId,
          ...(isLangRAG && { retain_originals: data.retain_originals }),
          defer_initialization: !canChooseVectors,
        });
        onNewKbCreated(res.uuid);
        toast.success(
          t(
            canChooseVectors
              ? 'knowledge.createKnowledgeBaseSuccess'
              : 'knowledge.knowledgeBaseDraftSaved',
          ),
        );
        return;
      }

      const baseline = JSON.parse(savedSnapshotRef.current);
      const patch: Partial<KnowledgeBase> = {};
      for (const key of ['name', 'description', 'emoji'] as const) {
        if (basicInfo[key] !== baseline.form[key]) patch[key] = basicInfo[key];
      }
      if (isLangRAG && data.retain_originals !== baseline.form.retain_originals)
        patch.retain_originals = data.retain_originals;
      if (!engineInitialized) {
        Object.assign(patch, settings, { initialize_engine: true });
      } else if (
        JSON.stringify(retrievalSettings) !== JSON.stringify(baseline.retrieval)
      ) {
        patch.retrieval_settings = settings.retrieval_settings;
      }

      const snapshot = JSON.stringify({
        form: { ...data, ...basicInfo },
        config: configSettings,
        retrieval: retrievalSettings,
      });
      if (Object.keys(patch).length) {
        await httpClient.updateKnowledgeBase(initKbId, patch);
        settingsSaved = true;
      }
      if (canChooseVectors) setStoredFullTextOnly(!vectorEnabled);
      setEngineInitialized(true);
      savedSnapshotRef.current = snapshot;
      for (const key of ['name', 'description', 'emoji'] as const) {
        if (data[key] !== basicInfo[key] && form.getValues(key) === data[key]) {
          form.setValue(key, basicInfo[key]);
        }
      }
      // If the second request fails, keep the pending choice dirty but
      // never replay already saved settings on the next attempt.
      if (canTransition && choice) await applyVectorChoice(choice);
      const dirty =
        JSON.stringify({ form: form.getValues(), ...draftRef.current }) !==
        snapshot;
      lastDirtyRef.current = dirty;
      onDirtyChange?.(dirty);
      onKbUpdated(initKbId);
      toast.success(t('knowledge.updateKnowledgeBaseSuccess'), feedback);
    } catch (err) {
      if (settingsSaved && initKbId) {
        onKbUpdated(initKbId);
        toast.error(t('knowledge.vectorIndex.partialSave'), {
          ...feedback,
          description: (err as CustomApiError).msg,
        });
        return;
      }
      toast.error(
        t(
          initKbId
            ? 'knowledge.updateKnowledgeBaseFailed'
            : 'knowledge.createKnowledgeBaseFailed',
        ) + (err as CustomApiError).msg,
        feedback,
      );
    } finally {
      savePending.current = false;
      onSavingChange?.(false);
    }
  };

  const retrievalFormItems = useMemo(
    () => parseCreationSchema(selectedEngine?.retrieval_schema),
    [selectedEngine?.retrieval_schema],
  );

  const guideSteps = useMemo<GuidedTourStep[]>(() => {
    const steps: GuidedTourStep[] = [
      {
        id: 'engine',
        target: isLangRAG
          ? '[data-guide="knowledge-engine-name"]'
          : '[data-guide="knowledge-engine"] [role="combobox"]',
        title: t('guidedTour.knowledge.engine.title'),
        description: t('guidedTour.knowledge.engine.description'),
        action: {
          href: KNOWLEDGE_ENGINE_MARKETPLACE_URL,
          label: t('guidedTour.knowledge.engine.action'),
        },
      },
    ];

    if (!isLangRAG && indexFields.length > 0) {
      steps.push({
        id: 'engine-parameters',
        target: '[data-guide="knowledge-engine-parameters"]',
        title: t('guidedTour.knowledge.parameters.title'),
        description: t('guidedTour.knowledge.parameters.description'),
      });
    }

    if (
      retrievalFormItems.length > 0 ||
      (isLangRAG && indexFields.length > 0)
    ) {
      steps.push({
        id: 'retrieval',
        target: '[data-guide="knowledge-retrieval"]',
        title: t('guidedTour.knowledge.retrieval.title'),
        description: t('guidedTour.knowledge.retrieval.description'),
      });
    }

    steps.push({
      id: 'save',
      target: '[data-guide="knowledge-config-save"]',
      title: t('guidedTour.knowledge.save.title'),
      description: t('guidedTour.knowledge.save.description'),
    });
    return steps;
  }, [indexFields, isLangRAG, retrievalFormItems, t]);

  if (loadFailed)
    return renderFrame(
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />,
    );
  if (!initialDataLoaded) return renderFrame(<EntityLoadState />);

  const indexParameters = showParameters && indexFields.length > 0 && (
    <fieldset
      disabled={locked}
      className="min-w-0"
      data-guide="knowledge-engine-parameters"
    >
      <DynamicFormComponent
        itemConfigList={indexFields}
        initialValues={configSettings}
        onSubmit={(val) =>
          updateSettings('config', val as Record<string, unknown>)
        }
        isEditing={locked}
        externalDependentValues={retrievalSettings}
        onValidate={(validateFn) => (configValidateRef.current = validateFn)}
      />
    </fieldset>
  );
  const retrievalParameters = showParameters &&
    retrievalFormItems.length > 0 && (
      <DynamicFormComponent
        itemConfigList={retrievalFormItems}
        hiddenItemNames={
          hideVectorFields ? ['search_type', 'vector_weight'] : undefined
        }
        initialValues={retrievalSettings}
        onSubmit={(val) =>
          updateSettings('retrieval', val as Record<string, unknown>)
        }
        externalDependentValues={configSettings}
        onValidate={(validateFn) => (retrievalValidateRef.current = validateFn)}
      />
    );

  return renderFrame(
    <Form {...form}>
      <form onSubmit={form.handleSubmit(onSubmit)} id="kb-form">
        <fieldset
          className="min-w-0 space-y-5"
          // Ordinary saves track a submitted snapshot and preserve later edits.
          // Initialization and index changes can replace the whole form.
          disabled={
            indexPending ||
            (form.formState.isSubmitting && (!locked || choice !== null))
          }
        >
          <Card
            data-guide="knowledge-basic"
            className={
              locked && isLangRAG
                ? 'gap-4 border-0 py-0 shadow-none [&>div]:px-0'
                : 'gap-4'
            }
          >
            <CardHeader
              className={
                isLangRAG ? 'flex items-center justify-between' : undefined
              }
            >
              <CardTitle>{t('knowledge.basicInfo')}</CardTitle>
              {!isLangRAG && (
                <CardDescription>
                  {t('knowledge.basicInfoDescription')}
                </CardDescription>
              )}
              <CardAction className="self-center [&>button]:size-10 [&>button]:text-xl">
                <FormField
                  control={form.control}
                  name="emoji"
                  render={({ field }) => (
                    <EmojiPicker
                      value={field.value}
                      onChange={field.onChange}
                      ariaLabel={t('common.icon')}
                    />
                  )}
                />
              </CardAction>
            </CardHeader>
            <CardContent className="space-y-4">
              <FormField
                control={form.control}
                name="name"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>
                      {t('knowledge.kbName')}
                      <span className="text-destructive">*</span>
                    </FormLabel>
                    <FormControl>
                      <Input {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="description"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('knowledge.kbDescription')}</FormLabel>
                    <FormControl>
                      <Input {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              {isLangRAG && (
                <FormField
                  control={form.control}
                  name="retain_originals"
                  render={({ field }) => (
                    <FormItem className="flex items-center justify-between gap-4">
                      <div className="space-y-1">
                        <FormLabel>{t('knowledge.retainOriginals')}</FormLabel>
                        <FormDescription className="text-xs leading-5">
                          {t('knowledge.retainOriginalsHint')}
                        </FormDescription>
                      </div>
                      <FormControl>
                        <Switch
                          checked={field.value}
                          onCheckedChange={field.onChange}
                        />
                      </FormControl>
                    </FormItem>
                  )}
                />
              )}
            </CardContent>
          </Card>

          {/* Knowledge engine selection and settings stay together. */}
          <Card
            data-guide="knowledge-engine"
            className={
              locked && isLangRAG
                ? 'rounded-none border-0 border-t pt-5 pb-0 shadow-none [&>div]:px-0'
                : undefined
            }
          >
            {!isLangRAG && (
              <CardHeader>
                <CardTitle>{t('knowledge.engineSettings')}</CardTitle>
                <CardDescription>
                  {t('knowledge.engineSettingsDescription')}
                </CardDescription>
              </CardHeader>
            )}
            <CardContent className="space-y-4">
              <FormField
                control={form.control}
                name="ragEngineId"
                render={({ field }) => (
                  <FormItem
                    className={
                      isEditing && isLangRAG
                        ? 'flex items-center justify-between'
                        : undefined
                    }
                  >
                    <FormLabel>
                      {t('knowledge.knowledgeEngine')}
                      {!isEditing && (
                        <span className="text-destructive">*</span>
                      )}
                    </FormLabel>
                    <FormControl>
                      {isEditing && isLangRAG ? (
                        <span
                          data-guide="knowledge-engine-name"
                          className="text-sm text-muted-foreground"
                        >
                          {selectedEngine
                            ? extractI18nObject(selectedEngine.name)
                            : field.value}
                        </span>
                      ) : (
                        <KnowledgeEngineSelect
                          engines={ragEngines}
                          value={field.value}
                          disabled={isEditing}
                          loading={loading}
                          installScope="knowledge-base-create"
                          onValueChange={handleEngineChange}
                          onInstalled={handleEngineInstalled}
                        />
                      )}
                    </FormControl>
                    {!isLangRAG &&
                      (!isEditing || !engineInitialized) &&
                      selectedEngine?.description && (
                        <FormDescription className="max-w-[28rem] leading-5">
                          {extractI18nObject(selectedEngine.description)}
                        </FormDescription>
                      )}
                    {isEditing && !isLangRAG && (
                      <FormDescription>
                        {t('knowledge.cannotChangeKnowledgeEngine')}
                      </FormDescription>
                    )}
                    <FormMessage />
                  </FormItem>
                )}
              />

              {canTransition && (
                <VectorIndexSettings
                  state={index}
                  modelFields={modelFields}
                  choice={choice}
                  onChange={setChoice}
                  loadFailed={indexFailed}
                  onReload={() => setIndexRefresh((n) => n + 1)}
                  onRetry={(next) => {
                    void applyVectorChoice(next).catch((err) =>
                      toast.error(
                        (err as CustomApiError).msg || t('common.error'),
                      ),
                    );
                  }}
                />
              )}
              {isLangRAG && mode === 'legacy' && (
                <p className="text-sm text-muted-foreground">
                  {t('knowledge.vectorIndex.legacy')}
                </p>
              )}
              {canChooseVectors && (
                <div className="flex items-center justify-between gap-4">
                  <label htmlFor="kb-vectors" className="text-sm font-medium">
                    {t('knowledge.enableVectors')}
                  </label>
                  <Switch
                    id="kb-vectors"
                    aria-describedby={
                      vectorEnabled ? 'kb-vectors-hint' : undefined
                    }
                    checked={vectorEnabled}
                    onCheckedChange={toggleVectors}
                  />
                </div>
              )}
              {showModel && (
                <fieldset
                  className="min-w-0 space-y-2"
                  disabled={locked}
                  data-guide="knowledge-vector-model"
                >
                  <DynamicFormComponent
                    itemConfigList={modelFields}
                    initialValues={configSettings}
                    isEditing={locked}
                    onSubmit={(val) => {
                      const model = (val as { embedding_model_uuid: string })
                        .embedding_model_uuid;
                      if (
                        model !== configSettings.embedding_model_uuid &&
                        !locked
                      ) {
                        setConfigSettings((current) => ({
                          ...current,
                          embedding_model_uuid: model,
                        }));
                      }
                    }}
                  />
                  {canChooseVectors && (
                    <p
                      id="kb-vectors-hint"
                      className="text-sm text-muted-foreground"
                    >
                      {t('knowledge.vectorRequirements')}
                    </p>
                  )}
                </fieldset>
              )}
              {!isLangRAG && indexParameters}
              {isLangRAG && (indexParameters || retrievalParameters) && (
                <details ref={tuningRef} className="group border-t pt-2">
                  <summary
                    data-guide="knowledge-retrieval"
                    className="flex cursor-pointer list-none items-center gap-2 rounded-md py-2 text-sm font-medium hover:text-primary focus-visible:ring-2 focus-visible:ring-ring [&::-webkit-details-marker]:hidden"
                  >
                    <ChevronRight
                      aria-hidden="true"
                      className="size-4 text-muted-foreground group-open:rotate-90 rtl:-scale-x-100"
                    />
                    {t('knowledge.retrievalTuning')}
                  </summary>
                  <div className="space-y-5 pt-3">
                    {retrievalParameters}
                    {indexParameters && (
                      <>
                        {retrievalParameters && <Separator />}
                        <div className="flex flex-wrap items-center gap-2">
                          <h3 className="text-sm font-semibold">
                            {t('knowledge.indexSettings')}
                          </h3>
                          <span className="text-xs text-muted-foreground">
                            {t('knowledge.engineSettingsReadonly')}
                          </span>
                        </div>
                        {indexParameters}
                      </>
                    )}
                  </div>
                </details>
              )}
            </CardContent>
          </Card>

          {!isLangRAG && retrievalParameters && (
            <Card data-guide="knowledge-retrieval">
              <CardHeader>
                <CardTitle>{t('knowledge.retrievalSettings')}</CardTitle>
                <CardDescription>
                  {t('knowledge.retrievalSettingsDescription')}
                </CardDescription>
              </CardHeader>
              <CardContent>{retrievalParameters}</CardContent>
            </Card>
          )}
        </fieldset>
      </form>
      <GuidedTour
        enabled={isEditing && guideEnabled && !(isLangRAG && locked)}
        storageKey="langbot_knowledge_detail_guide_v1"
        steps={guideSteps}
        testId="knowledge-detail-guide"
      />
    </Form>,
  );
}
