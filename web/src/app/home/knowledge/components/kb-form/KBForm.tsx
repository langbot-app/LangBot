import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { spaceLink } from '@/lib/space-link';
import {
  ChevronRight,
  Info,
  Loader2,
  BookOpen,
  Database,
  Layers,
  SlidersHorizontal,
  type LucideIcon,
} from 'lucide-react';
import EntityLoadState from '@/components/EntityLoadState';
import {
  type ReactNode,
  useCallback,
  useEffect,
  useEffectEvent,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useForm, useWatch, useFormContext } from 'react-hook-form';
import { useNavigate } from 'react-router-dom';
import { CreateFlow } from '@/app/home/components/create-flow';
import { useWorkspaceQuotaStatus } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';
import { knowledgeErrorMessage } from '../../knowledge-error';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useTranslation } from 'react-i18next';
import { Input } from '@/components/ui/input';
import { Alert, AlertDescription } from '@/components/ui/alert';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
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
import { httpClient } from '@/app/infra/http/HttpClient';
import { Switch } from '@/components/ui/switch';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import type {
  KnowledgeBase,
  KnowledgeEngine,
  VectorIndexStatus,
} from '@/app/infra/entities/api';
import { CustomApiError } from '@/app/infra/entities/common';
import { toast } from 'sonner';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';
import { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';
import {
  DynamicFormItemConfig,
  getDefaultValues,
  parseDynamicFormItemType,
} from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import { UUID } from 'uuidjs';
import KnowledgeEngineGallery from './KnowledgeEngineGallery';
import EngineSummary from './EngineSummary';
import VectorIndexSettings, {
  type VectorChoice,
  updatingIndex,
} from './VectorIndexSettings';
import { useCurrentWorkspace } from '@/app/infra/http';
import GuidedTour, {
  GuidedTourStep,
} from '@/app/home/components/guided-tour/GuidedTour';

const KNOWLEDGE_ENGINE_MARKETPLACE_URL = spaceLink(
  'https://space.langbot.app/market?type=plugin&component=KnowledgeEngine',
  'knowledge_form',
);

const VISION_FIELDS = ['enable_vision', 'vision_llm_model_uuid'];

const LANGRAG_CHUNK_SETTINGS = [
  'chunk_size',
  'overlap',
  'parent_chunk_size',
  'child_chunk_size',
];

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

function SettingsSection({
  title,
  description,
  icon: Icon,
  guide,
  children,
}: {
  title: string;
  description: string;
  icon: LucideIcon;
  guide: string;
  children: ReactNode;
}) {
  return (
    <section
      data-guide={guide}
      className="grid min-w-0 gap-4 border-t border-border/60 py-4 first:border-0 first:pt-0 last:pb-0 @2xl/settings:border-0 @2xl/settings:grid-cols-[12rem_minmax(0,1fr)] @2xl/settings:gap-8"
    >
      <div className="space-y-1.5">
        <h3 className="flex items-start gap-2 text-sm font-semibold">
          <Icon
            className="mt-0.5 size-4 shrink-0 text-muted-foreground"
            aria-hidden="true"
          />
          {title}
        </h3>
        <p className="text-xs leading-5 text-muted-foreground">{description}</p>
      </div>
      <div className="min-w-0 space-y-4">{children}</div>
    </section>
  );
}

export default function KBForm({
  initKbId,
  engineUnavailable = false,
  onNewKbCreated,
  onKbUpdated,
  onDirtyChange,
  onSavingChange,
  guideEnabled = true,
  renderFrame = (content) => content,
}: {
  initKbId?: string;
  engineUnavailable?: boolean;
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
  const isEditing = Boolean(initKbId);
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
  const revision = useRef<string | undefined>(undefined);
  const savePending = useRef(false);
  const isInitializing = useRef(true);
  const loadVersion = useRef(0);
  const initialSettings = useRef(new Set<'config' | 'retrieval' | 'vision'>());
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
  const isLangRAG = selectedEngineId === 'langbot-team/LangRAG';
  const configFormItems = useMemo(() => {
    const items = parseCreationSchema(selectedEngine?.creation_schema);
    if (!isLangRAG) return items;
    // Older LangRAG schemas still call the chunking strategy "Index Type".
    const strategy = items.find((item) => item.name === 'index_type');
    if (strategy) {
      strategy.label = {
        ...strategy.label,
        en_US: 'Chunking Strategy',
        zh_Hans: '分块策略',
      };
    }
    return items;
  }, [isLangRAG, selectedEngine?.creation_schema]);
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
  // Existing bases can change parsing for future uploads without
  // unlocking the embedding model or the chunking parameters.
  const visionFields = useMemo(
    () =>
      isLangRAG && locked
        ? configFormItems.filter((item) => VISION_FIELDS.includes(item.name))
        : [],
    [configFormItems, isLangRAG, locked],
  );
  const indexFields = useMemo(
    () =>
      isLangRAG
        ? configFormItems.filter(
            (item) =>
              item.name !== 'embedding_model_uuid' &&
              !visionFields.includes(item),
          )
        : configFormItems,
    [configFormItems, isLangRAG, visionFields],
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
    initKbId &&
    !engineUnavailable &&
    locked &&
    isLangRAG &&
    (mode === 'full_text' || mode === 'hybrid'),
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
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [indexingOpen, setIndexingOpen] = useState(false);
  const [modelRequired, setModelRequired] = useState(false);
  const missingModel =
    (showModel && !locked && !configSettings.embedding_model_uuid) ||
    (choice?.enabled && !choice.model);
  const modelWarning = useRef<HTMLParagraphElement>(null);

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
    origin: 'config' | 'retrieval' | 'vision' = slot,
  ) {
    // The model selector and index fields share creation_settings.
    if (isLangRAG) values = { ...draftRef.current[slot], ...values };
    // Normalize only this form's initial emission. Never absorb another field's
    // edits or depend on a timer to decide when the user may start typing.
    if (initialSettings.current.delete(origin) && savedSnapshotRef.current) {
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
    (engineUnavailable ? Promise.resolve() : loadRagEngines(version))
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
    // loadKbConfig is an Effect Event. A new dirty-state callback must not reload a draft.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initKbId, loadAttempt, engineUnavailable]);

  // Auto-select first engine when engines are loaded and no selection
  useEffect(() => {
    if (ragEngines.length > 0 && !selectedEngineId && !isEditing) {
      if (suppressNextAutoSelectRef.current) {
        suppressNextAutoSelectRef.current = false;
        return;
      }
      const firstEngine = ragEngines[0];
      setSelectedEngineId(firstEngine.plugin_id);
      form.setValue('ragEngineId', firstEngine.plugin_id, {
        shouldValidate: true,
      });
      const formItems = parseCreationSchema(firstEngine.creation_schema);
      if (formItems.length > 0) {
        setConfigSettings(getDefaultValues(formItems));
      }
      const retrievalItems = parseCreationSchema(firstEngine.retrieval_schema);
      if (retrievalItems.length > 0) {
        setRetrievalSettings(getDefaultValues(retrievalItems));
      }
    }
  }, [ragEngines, selectedEngineId, isEditing, form]);

  const loadRagEngines = async (version: number) => {
    setLoading(true);
    try {
      const resp = await httpClient.getKnowledgeEngines();
      if (version === loadVersion.current) setRagEngines(resp.engines);
    } finally {
      if (version === loadVersion.current) setLoading(false);
    }
  };

  const loadKbConfig = useEffectEvent(async (kbId: string, version: number) => {
    try {
      isInitializing.current = true;

      const res = await httpClient.getKnowledgeBase(kbId);
      if (version !== loadVersion.current) return;
      const kb = res.base;
      revision.current = kb.config_revision;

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
      initialSettings.current = new Set(['config', 'retrieval', 'vision']);
      isInitializing.current = false;
      lastDirtyRef.current = kb.initialized === false;
      onDirtyChange?.(lastDirtyRef.current);
    } catch (err) {
      if (version === loadVersion.current) isInitializing.current = false;
      throw err;
    }
  });

  const handleEngineChange = useCallback(
    (engineId: string) => {
      if (!engineId || engineId === form.getValues('ragEngineId')) return;
      const engine = ragEngines.find(
        (candidate) => candidate.plugin_id === engineId,
      );
      if (!engine) return;
      initialSettings.current.clear();
      setVectorEnabled(false);
      setSelectedEngineId(engineId);
      form.setValue('ragEngineId', engineId, {
        shouldDirty: true,
        shouldTouch: true,
        shouldValidate: true,
      });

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
    setModelRequired(false);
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
    if (engineUnavailable || savePending.current || indexPending) return;
    savePending.current = true;
    onSavingChange?.(true);
    // Keep submit feedback clear of the settings dialog's footer.
    const feedback = { position: 'top-center' } as const;
    let settingsSaved = false;
    try {
      if (missingModel) {
        setIndexingOpen(true);
        setModelRequired(true);
        requestAnimationFrame(() => {
          const warning = modelWarning.current;
          const selector = warning
            ?.closest('form')
            ?.querySelector<HTMLElement>(
              '[data-guide="knowledge-vector-model"] [role="combobox"]',
            );
          selector?.scrollIntoView({ block: 'nearest' });
          warning?.scrollIntoView({ block: 'nearest' });
          selector?.focus({ preventScroll: true });
        });
        return;
      }
      if (
        showParameters &&
        indexFields.length > 0 &&
        configValidateRef.current &&
        !(await configValidateRef.current())
      ) {
        setAdvancedOpen(true);
        setIndexingOpen(true);
        toast.error(t('knowledge.engineSettingsInvalid'), feedback);
        return;
      }
      if (
        showParameters &&
        retrievalFormItems.length > 0 &&
        retrievalValidateRef.current &&
        !(await retrievalValidateRef.current())
      ) {
        setAdvancedOpen(true);
        setIndexingOpen(true);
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
      if (
        visionFields.some(
          ({ name }) => configSettings[name] !== baseline.config[name],
        )
      ) {
        patch.creation_settings = {
          enable_vision: configSettings.enable_vision === true,
          vision_llm_model_uuid: configSettings.vision_llm_model_uuid || '',
        };
      }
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
        const result = await httpClient.updateKnowledgeBase(
          initKbId,
          patch,
          revision.current,
        );
        revision.current = result?.revision ?? revision.current;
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
      // Indexing is asynchronous. Its own progress and retry panel stays
      // visible, so a concurrent success notice would contradict a failure.
      if (!(canTransition && choice)) {
        toast.success(t('knowledge.updateKnowledgeBaseSuccess'), feedback);
      }
    } catch (err) {
      if ((err as CustomApiError).code === 'config_conflict') {
        toast.error(t('plugins.configConflict'), feedback);
        return;
      }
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
        ) + (knowledgeErrorMessage(err) || t('common.error')),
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
        target: isEditing
          ? '[data-guide="knowledge-engine-name"]'
          : '[data-guide="knowledge-engine"] [role="radiogroup"]',
        title: t('guidedTour.knowledge.engine.title'),
        description: t('guidedTour.knowledge.engine.description'),
        action: {
          href: KNOWLEDGE_ENGINE_MARKETPLACE_URL,
          label: t('guidedTour.knowledge.engine.action'),
        },
      },
    ];

    if (indexFields.length > 0) {
      steps.push({
        id: 'engine-parameters',
        target: '[data-guide="knowledge-engine-parameters"]',
        title: t('guidedTour.knowledge.parameters.title'),
        description: t('guidedTour.knowledge.parameters.description'),
      });
    }

    if (retrievalFormItems.length > 0) {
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
  }, [indexFields, isEditing, retrievalFormItems, t]);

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
        advancedItemNames={isLangRAG ? LANGRAG_CHUNK_SETTINGS : undefined}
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
  const showIndexing =
    !engineUnavailable && isLangRAG && (isEditing || canChooseVectors);
  const readonlyHint = locked && (
    <Badge variant="secondary" className="font-normal">
      {t('knowledge.engineSettingsReadonly')}
    </Badge>
  );

  // Collapsed by default: the defaults suit most knowledge bases. Content
  // stays mounted so dynamic forms keep their values and validators.
  function advanced(label: string, content: ReactNode, guide?: string) {
    return (
      <Collapsible
        open={advancedOpen}
        onOpenChange={setAdvancedOpen}
        className="pt-1"
      >
        <CollapsibleTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            data-guide={guide}
            className="-mx-2 h-9 gap-2 px-2 text-sm font-medium"
          >
            <ChevronRight
              aria-hidden="true"
              className="size-4 text-muted-foreground transition-transform data-[open=true]:rotate-90 rtl:-scale-x-100"
              data-open={advancedOpen}
            />
            {label}
          </Button>
        </CollapsibleTrigger>
        <CollapsibleContent
          forceMount
          className="space-y-5 pt-3 data-[state=closed]:hidden"
        >
          {content}
        </CollapsibleContent>
      </Collapsible>
    );
  }

  const switchRow = (
    id: string,
    label: string,
    hint: string | undefined,
    control: ReactNode,
  ) => (
    <div className="flex items-center justify-between gap-4">
      <div className="space-y-1">
        <label htmlFor={id} className="text-sm font-medium leading-none">
          {label}
        </label>
        {hint && (
          <p
            id={`${id}-hint`}
            className="text-sm leading-relaxed text-muted-foreground"
          >
            {hint}
          </p>
        )}
      </div>
      {control}
    </div>
  );

  const indexingFields = showIndexing && (
    <>
      {canTransition && (
        <VectorIndexSettings
          state={index}
          modelFields={modelFields}
          choice={choice}
          onChange={(next) => {
            setChoice(next);
            setModelRequired(false);
          }}
          loadFailed={indexFailed}
          onReload={() => setIndexRefresh((n) => n + 1)}
          onRetry={(next) => {
            void applyVectorChoice(next).catch((err) =>
              toast.error((err as CustomApiError).msg || t('common.error')),
            );
          }}
        />
      )}
      {locked && (mode === 'legacy' || mode === 'vector') && (
        <p className="text-sm text-muted-foreground">
          {t('knowledge.vectorIndex.legacy')}
        </p>
      )}
      {canChooseVectors &&
        switchRow(
          'kb-vectors',
          t('knowledge.enableVectors'),
          vectorEnabled ? t('knowledge.vectorRequirements') : undefined,
          <Switch
            id="kb-vectors"
            aria-describedby={vectorEnabled ? 'kb-vectors-hint' : undefined}
            checked={vectorEnabled}
            onCheckedChange={toggleVectors}
          />,
        )}
      {showModel && (
        <fieldset
          className="min-w-0"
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
              if (model !== configSettings.embedding_model_uuid && !locked) {
                setModelRequired(false);
                setConfigSettings((current) => ({
                  ...current,
                  embedding_model_uuid: model,
                }));
              }
            }}
          />
        </fieldset>
      )}
      {modelRequired && missingModel && (
        <p
          ref={modelWarning}
          role="alert"
          className="-mt-2 scroll-my-4 text-sm text-destructive"
        >
          {t('knowledge.embeddingModelRequired')}
        </p>
      )}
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
              <Switch checked={field.value} onCheckedChange={field.onChange} />
            </FormControl>
          </FormItem>
        )}
      />
      {visionFields.length > 0 && (
        <DynamicFormComponent
          itemConfigList={visionFields}
          initialValues={configSettings}
          onSubmit={(val) =>
            updateSettings('config', val as Record<string, unknown>, 'vision')
          }
        />
      )}
      {indexParameters && (
        <div className="space-y-4 pt-2">
          {readonlyHint}
          {indexParameters}
        </div>
      )}
      {!isEditing &&
        retrievalParameters &&
        advanced(
          t('knowledge.retrievalTuning'),
          retrievalParameters,
          'knowledge-retrieval',
        )}
    </>
  );

  const busy =
    indexPending ||
    (form.formState.isSubmitting && (!locked || choice !== null));

  const iconPicker = (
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
  );
  const basicFields = (
    <>
      <FormField
        control={form.control}
        name="name"
        render={({ field }) => (
          <FormItem className="min-w-0">
            <FormLabel>
              {t('knowledge.kbName')}
              <span className="text-destructive">*</span>
            </FormLabel>
            <div className="flex min-w-0 items-center gap-2 [&>button]:size-9 [&>button]:shrink-0 [&>button]:text-lg">
              {iconPicker}
              <FormControl>
                <Input
                  {...field}
                  placeholder={
                    isEditing ? undefined : t('resourceUx.knowledgeName')
                  }
                />
              </FormControl>
            </div>
            <FormMessage />
          </FormItem>
        )}
      />
      <FormField
        control={form.control}
        name="description"
        render={({ field }) => (
          <FormItem className="min-w-0">
            <FormLabel>
              {t('knowledge.kbDescription')}{' '}
              {!isEditing && (
                <span className="font-normal text-muted-foreground">
                  {t('common.optional')}
                </span>
              )}
            </FormLabel>
            <FormControl>
              <Input {...field} />
            </FormControl>
            <FormMessage />
          </FormItem>
        )}
      />
    </>
  );

  // ==================== Create ====================
  if (!isEditing)
    return (
      <Form {...form}>
        <CreateKnowledge
          saving={busy}
          engine={selectedEngine}
          onSubmit={form.handleSubmit(onSubmit)}
          basic={basicFields}
          gallery={
            <FormField
              control={form.control}
              name="ragEngineId"
              render={({ field }) => (
                <FormItem>
                  <KnowledgeEngineGallery
                    engines={ragEngines}
                    value={field.value}
                    loading={loading}
                    installScope="knowledge-base-create"
                    onRefresh={() =>
                      loadRagEngines(loadVersion.current).catch(() =>
                        toast.error(t('common.loadFailed')),
                      )
                    }
                    onValueChange={handleEngineChange}
                    onInstalled={handleEngineInstalled}
                  />
                  <FormMessage />
                </FormItem>
              )}
            />
          }
          indexing={indexingFields}
          indexingOpen={indexingOpen}
          onIndexingChange={setIndexingOpen}
          vectorEnabled={vectorEnabled}
        />
      </Form>
    );

  // ==================== Edit ====================
  // Keep the form state above the dialog so closing it preserves pending edits.
  return renderFrame(
    <Form {...form}>
      <form onSubmit={form.handleSubmit(onSubmit)} id="kb-form">
        {!engineInitialized && !engineUnavailable && (
          <Alert
            role="status"
            className="mb-5 border-amber-500/40 bg-amber-500/10"
          >
            <Info aria-hidden="true" />
            <AlertDescription>
              {t('knowledge.page.setupRequiredHint')}
            </AlertDescription>
          </Alert>
        )}
        <fieldset
          className="@container/settings min-w-0"
          disabled={busy || engineUnavailable}
        >
          <SettingsSection
            guide="knowledge-basic"
            title={t('knowledge.basicInfo')}
            description={t('knowledge.basicInfoDescription')}
            icon={BookOpen}
          >
            {basicFields}
          </SettingsSection>
          <SettingsSection
            guide="knowledge-engine"
            title={t('knowledge.knowledgeEngine')}
            description={t('knowledge.cannotChangeKnowledgeEngine')}
            icon={Layers}
          >
            {engineUnavailable ? (
              <p className="break-all rounded-md bg-muted p-3 font-mono text-sm">
                {selectedEngineId || t('knowledge.unknownEngine')}
              </p>
            ) : (
              <EngineSummary
                pluginId={selectedEngineId}
                name={selectedEngine?.name}
                description={selectedEngine?.description}
                capabilities={selectedEngine?.capabilities}
              />
            )}
            {!isLangRAG && indexParameters && (
              <>
                <div className="flex flex-wrap items-center gap-2">
                  <h4 className="text-sm font-semibold">
                    {t('knowledge.engineSettings')}
                  </h4>
                  {readonlyHint}
                </div>
                {indexParameters}
              </>
            )}
          </SettingsSection>
          {indexingFields && (
            <SettingsSection
              guide="knowledge-indexing"
              title={t('knowledge.page.indexing')}
              description={t('knowledge.page.indexingDescription')}
              icon={Database}
            >
              {indexingFields}
            </SettingsSection>
          )}
          {retrievalParameters && (
            <SettingsSection
              guide="knowledge-retrieval"
              title={t('knowledge.retrievalSettings')}
              description={t('knowledge.retrievalSettingsDescription')}
              icon={SlidersHorizontal}
            >
              {retrievalParameters}
            </SettingsSection>
          )}
        </fieldset>
      </form>
      <GuidedTour
        enabled={guideEnabled && !(isLangRAG && locked)}
        storageKey="langbot_knowledge_detail_guide_v1"
        steps={guideSteps}
        testId="knowledge-detail-guide"
      />
    </Form>,
  );
}

function CreateKnowledge({
  saving,
  engine,
  basic,
  gallery,
  indexing,
  indexingOpen,
  onIndexingChange,
  vectorEnabled,
  onSubmit,
}: {
  saving: boolean;
  engine?: KnowledgeEngine;
  basic: ReactNode;
  gallery: ReactNode;
  indexing: ReactNode;
  indexingOpen: boolean;
  onIndexingChange: (open: boolean) => void;
  vectorEnabled: boolean;
  onSubmit: () => Promise<void>;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { knowledgeBases: quota } = useWorkspaceQuotaStatus();
  const canManage =
    !!useCurrentWorkspace()?.permissions.includes('resource.manage');
  const [step, setStep] = useState(0);
  const form = useFormContext<z.infer<ReturnType<typeof getFormSchema>>>();
  const [name, description, emoji, retain] = useWatch({
    control: form.control,
    name: ['name', 'description', 'emoji', 'retain_originals'],
  });
  const review = step === 2;
  const disabled =
    saving || !canManage || quota.disabled || (step > 0 && !engine);

  async function advance() {
    if (disabled) return;
    if (review) return onSubmit();
    if (
      await form.trigger(step === 0 ? 'name' : 'ragEngineId', {
        shouldFocus: true,
      })
    )
      setStep(step + 1);
  }

  return (
    <form
      id="kb-form"
      onSubmit={(event) => {
        event.preventDefault();
        void advance();
      }}
    >
      <CreateFlow
        className="wrap-anywhere"
        steps={[
          t('common.name'),
          t('knowledge.knowledgeEngine'),
          t('resourceUx.review'),
        ]}
        step={step}
        title={
          [
            t('knowledge.createKnowledgeBase'),
            t('knowledge.page.chooseEngine'),
            name.trim(),
          ][step]
        }
        description={
          [
            t('resourceUx.knowledgeHint'),
            t('knowledge.page.engineHint'),
            indexing
              ? t('resourceUx.addDocs')
              : t('knowledge.page.setupAfterCreate'),
          ][step]
        }
        onCancel={saving ? undefined : () => navigate('/home/knowledge')}
        onBack={step && !saving ? () => setStep(step - 1) : undefined}
        aside={
          step === 0 &&
          !disabled && (
            <AssistantAction task="plan" className="-ml-2 min-h-10" />
          )
        }
        actions={
          canManage && (
            <Button
              type="submit"
              disabled={disabled}
              aria-describedby={quota.disabled ? 'knowledge-quota' : undefined}
              data-guide={review ? 'knowledge-submit' : undefined}
            >
              {saving && (
                <Loader2 className="animate-spin" aria-hidden="true" />
              )}
              {saving
                ? t('common.saving')
                : review
                  ? t(indexing ? 'common.create' : 'botUx.createDraft')
                  : t('common.next')}
            </Button>
          )
        }
      >
        {canManage && quota.disabled && (
          <p
            id="knowledge-quota"
            role="status"
            className="mb-5 rounded-(--lb-radius-button) bg-muted px-4 py-3 text-sm leading-relaxed"
          >
            {quota.loading
              ? t('limitation.quotaLoadingTooltip')
              : t('knowledgeTasks.libraryLimit', { max: quota.max })}
          </p>
        )}
        {!canManage && (
          <p className="mb-4 text-sm text-muted-foreground">
            {t('usePrompt.noPermissionHint')}
          </p>
        )}
        <fieldset disabled={saving || !canManage} className="min-w-0">
          {step === 0 && (
            <div className="space-y-5" data-guide="knowledge-basic">
              {basic}
            </div>
          )}
          {step > 0 && (
            <div hidden={review} data-guide="knowledge-engine">
              {gallery}
            </div>
          )}
          {review && engine && (
            <div className="space-y-5">
              <div className="space-y-4 rounded-(--lb-radius-card) bg-muted p-5 text-sm wrap-anywhere">
                {description?.trim() && (
                  <p>
                    {emoji} {description.trim()}
                  </p>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-muted-foreground">
                    {t('knowledge.knowledgeEngine')}
                  </span>
                  <span className="font-medium">
                    {extractI18nObject(engine.name) || engine.plugin_id}
                  </span>
                </div>
                {indexing && (
                  <>
                    {[
                      [t('knowledge.enableVectors'), vectorEnabled],
                      [t('knowledge.retainOriginals'), retain],
                    ].map(([label, enabled]) => (
                      <div
                        key={String(label)}
                        className="flex flex-wrap items-center justify-between gap-2"
                      >
                        <span className="text-muted-foreground">{label}</span>
                        <span>
                          {t(enabled ? 'schedules.yes' : 'schedules.no')}
                        </span>
                      </div>
                    ))}
                    {!vectorEnabled && (
                      <p className="text-muted-foreground">
                        {t('resourceUx.fullText')}
                      </p>
                    )}
                  </>
                )}
              </div>
              {indexing && (
                <Collapsible
                  open={indexingOpen}
                  onOpenChange={onIndexingChange}
                >
                  <CollapsibleTrigger asChild>
                    <Button
                      variant="ghost"
                      type="button"
                      className="group h-auto min-h-10 w-full justify-start rounded-(--lb-radius-button) px-3"
                    >
                      <ChevronRight className="size-4 transition-transform group-data-[state=open]:rotate-90" />
                      {t('knowledge.page.indexing')}
                    </Button>
                  </CollapsibleTrigger>
                  <CollapsibleContent
                    forceMount
                    className="space-y-5 pt-3 data-[state=closed]:hidden"
                  >
                    {indexing}
                  </CollapsibleContent>
                </Collapsible>
              )}
            </div>
          )}
        </fieldset>
      </CreateFlow>
    </form>
  );
}
