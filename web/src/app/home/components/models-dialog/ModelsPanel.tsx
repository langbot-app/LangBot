import { spaceLink } from '@/lib/space-link';
import { useState, useEffect } from 'react';
import { Plus, Boxes } from 'lucide-react';
import { httpClient, systemInfo } from '@/app/infra/http/HttpClient';
import { ModelProvider, ReasoningConfig } from '@/app/infra/entities/api';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import ProviderForm from './component/provider-form/ProviderForm';
import { ProviderCard } from './components';
import {
  ExtraArg,
  DEFAULT_REASONING_CONFIG,
  ModelType,
  ScanModelsResult,
  SelectedScannedModel,
  TestResult,
  ProviderModels,
  LANGBOT_MODELS_PROVIDER_REQUESTER,
} from './types';
import { CustomApiError } from '@/app/infra/entities/common';
import { PanelBody, SettingsEmpty } from '../settings-dialog/panel-layout';
import { useCurrentWorkspace } from '@/app/infra/http';
import type { WorkspaceSpaceBilling } from '@/app/infra/entities/workspace';
import { useLangBotModelAvailability } from '../model-availability/useLangBotModelAvailability';

interface ModelsPanelProps {
  // True when this panel is the active section and the dialog is open.
  active: boolean;
  // Notify parent when a nested modal (provider form) should block outer-close.
  onBlockingChange?: (blocking: boolean) => void;
}

type ExtraArgValue = string | number | boolean | Record<string, unknown>;

function convertExtraArgsToObject(
  args: ExtraArg[],
): Record<string, ExtraArgValue> {
  const obj: Record<string, ExtraArgValue> = {};
  args.forEach((arg) => {
    if (!arg.key.trim()) return;
    if (arg.type === 'number') {
      obj[arg.key] = Number(arg.value);
    } else if (arg.type === 'boolean') {
      obj[arg.key] = arg.value === 'true';
    } else if (arg.type === 'object') {
      const raw = arg.value.trim() || '{}';
      let parsed: unknown;
      try {
        parsed = JSON.parse(raw);
      } catch {
        throw new Error(`Invalid JSON for extra parameter "${arg.key}"`);
      }
      if (
        parsed === null ||
        typeof parsed !== 'object' ||
        Array.isArray(parsed)
      ) {
        throw new Error(`Extra parameter "${arg.key}" must be a JSON object`);
      }
      obj[arg.key] = parsed as Record<string, unknown>;
    } else {
      obj[arg.key] = arg.value;
    }
  });
  return obj;
}

function parseContextLength(
  value: number | null | undefined,
  invalidMessage: string,
): number | null {
  if (value === undefined || value === null) return null;
  if (!Number.isInteger(value) || value <= 0) {
    throw new Error(invalidMessage);
  }
  return value;
}

export default function ModelsPanel({
  active,
  onBlockingChange,
}: ModelsPanelProps) {
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const canManage =
    currentWorkspace?.permissions.includes('provider_secret.manage') ?? false;
  const {
    metadata: langbotModelMetadata,
    loaded: langbotModelAvailabilityLoaded,
  } = useLangBotModelAvailability(active && !systemInfo.disable_models_service);

  const [providers, setProviders] = useState<ModelProvider[]>([]);
  const [spaceBilling, setSpaceBilling] =
    useState<WorkspaceSpaceBilling | null>(null);

  // Expanded providers and their models
  const [expandedProviders, setExpandedProviders] = useState<Set<string>>(
    new Set(),
  );
  const [providerModels, setProviderModels] = useState<
    Record<string, ProviderModels>
  >({});
  const [loadingProviders, setLoadingProviders] = useState<Set<string>>(
    new Set(),
  );

  // Provider form modal
  const [providerFormOpen, setProviderFormOpen] = useState(false);
  const [editingProviderId, setEditingProviderId] = useState<string | null>(
    null,
  );

  // Map of requester name -> support_type[] (from requester manifests),
  // used to restrict which model-type tabs are shown when adding models.
  const [requesterSupportTypes, setRequesterSupportTypes] = useState<
    Record<string, string[]>
  >({});

  // Popover states
  const [addModelPopoverOpen, setAddModelPopoverOpen] = useState<string | null>(
    null,
  );
  const [editModelPopoverOpen, setEditModelPopoverOpen] = useState<
    string | null
  >(null);
  const [deleteConfirmOpen, setDeleteConfirmOpen] = useState<string | null>(
    null,
  );

  // Form states
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isTesting, setIsTesting] = useState(false);
  const [testResult, setTestResult] = useState<TestResult | null>(null);

  // Track if providers have been loaded initially
  const [providersLoaded, setProvidersLoaded] = useState(false);

  // Separate LangBot Models provider (hide when models service is disabled)
  const langbotProvider = systemInfo.disable_models_service
    ? undefined
    : providers.find((p) => p.requester === LANGBOT_MODELS_PROVIDER_REQUESTER);
  const otherProviders = providers.filter(
    (p) => p.requester !== LANGBOT_MODELS_PROVIDER_REQUESTER,
  );

  useEffect(() => {
    if (active) {
      loadWorkspaceBilling();
      loadProviders();
      loadRequesterSupportTypes();
    }
  }, [active]);

  // Notify parent of blocking state so it can guard outer-close.
  useEffect(() => {
    onBlockingChange?.(providerFormOpen);
  }, [providerFormOpen, onBlockingChange]);

  // Auto-expand LangBot Models when no external providers exist
  useEffect(() => {
    if (providersLoaded && langbotProvider && otherProviders.length === 0) {
      if (!expandedProviders.has(langbotProvider.uuid)) {
        setExpandedProviders(new Set([langbotProvider.uuid]));
        if (!providerModels[langbotProvider.uuid]) {
          loadProviderModels(langbotProvider.uuid);
        }
      }
    }
  }, [providersLoaded, providers]);

  async function loadWorkspaceBilling() {
    try {
      setSpaceBilling(await httpClient.getWorkspaceSpaceBilling());
    } catch {
      setSpaceBilling(null);
    }
  }

  async function loadProviders() {
    try {
      const resp = await httpClient.getModelProviders();
      setProviders(resp.providers);
      setProvidersLoaded(true);
    } catch (err) {
      console.error('Failed to load providers', err);
      toast.error(t('models.loadError'));
    }
  }

  async function loadRequesterSupportTypes() {
    try {
      const resp = await httpClient.getProviderRequesters();
      const map: Record<string, string[]> = {};
      for (const r of resp.requesters) {
        map[r.name] = r.spec?.support_type ?? [];
      }
      setRequesterSupportTypes(map);
    } catch (err) {
      console.error('Failed to load requester support types', err);
    }
  }

  async function loadProviderModels(providerUuid: string, silent = false) {
    if (loadingProviders.has(providerUuid)) return;

    if (!silent) {
      setLoadingProviders((prev) => new Set(prev).add(providerUuid));
    }
    try {
      const [llmResp, embeddingResp, rerankResp, asrResp, ttsResp] =
        await Promise.all([
          httpClient.getProviderLLMModels(providerUuid),
          httpClient.getProviderEmbeddingModels(providerUuid),
          httpClient.getProviderRerankModels(providerUuid),
          httpClient.getProviderASRModels(providerUuid),
          httpClient.getProviderTTSModels(providerUuid),
        ]);
      setProviderModels((prev) => ({
        ...prev,
        [providerUuid]: {
          llm: llmResp.models,
          embedding: embeddingResp.models,
          rerank: rerankResp.models,
          asr: asrResp.models,
          tts: ttsResp.models,
        },
      }));
    } catch (err) {
      console.error('Failed to load models', err);
    } finally {
      if (!silent) {
        setLoadingProviders((prev) => {
          const next = new Set(prev);
          next.delete(providerUuid);
          return next;
        });
      }
    }
  }

  function toggleProvider(providerUuid: string) {
    setExpandedProviders((prev) => {
      const next = new Set(prev);
      if (next.has(providerUuid)) {
        next.delete(providerUuid);
      } else {
        next.add(providerUuid);
        if (!providerModels[providerUuid]) {
          loadProviderModels(providerUuid);
        }
      }
      return next;
    });
  }

  function handleCreateProvider() {
    setEditingProviderId(null);
    setProviderFormOpen(true);
  }

  function handleEditProvider(providerId: string) {
    setEditingProviderId(providerId);
    setProviderFormOpen(true);
  }

  async function handleDeleteProvider(providerId: string) {
    try {
      await httpClient.deleteModelProvider(providerId);
      toast.success(t('models.providerDeleted'));
      loadProviders();
    } catch (err) {
      toast.error(t('models.providerDeleteError') + (err as Error).message);
    }
  }

  async function handleSpaceLogin() {
    try {
      const currentOrigin = window.location.origin;
      const redirectUri = `${currentOrigin}/auth/space/callback?mode=bind`;
      const response = await httpClient.getSpaceBindAuthorizeUrl(redirectUri);
      window.location.href = spaceLink(response.authorize_url, 'models');
    } catch {
      toast.error(t('common.spaceLoginFailed'));
    }
  }

  async function handleAddModel(
    providerUuid: string,
    modelType: ModelType,
    name: string,
    abilities: string[],
    extraArgs: ExtraArg[],
    reasoningConfig: ReasoningConfig,
    contextLength?: number | null,
  ) {
    if (!name.trim()) {
      toast.error(t('models.modelNameRequired'));
      return;
    }
    setIsSubmitting(true);
    try {
      const extraArgsObj = convertExtraArgsToObject(extraArgs);

      if (modelType === 'llm') {
        await httpClient.createProviderLLMModel({
          name,
          provider_uuid: providerUuid,
          abilities,
          reasoning_config: reasoningConfig,
          context_length: parseContextLength(
            contextLength,
            t('models.contextLengthInvalid'),
          ),
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'embedding') {
        await httpClient.createProviderEmbeddingModel({
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'rerank') {
        await httpClient.createProviderRerankModel({
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'asr') {
        await httpClient.createProviderASRModel({
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      } else {
        await httpClient.createProviderTTSModel({
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      }
      setAddModelPopoverOpen(null);
      loadProviderModels(providerUuid, true);
      loadProviders();
    } catch (err) {
      toast.error(t('models.createError') + (err as Error).message);
    } finally {
      setIsSubmitting(false);
    }
  }

  async function handleScanModels(
    providerUuid: string,
    modelType?: ModelType,
  ): Promise<ScanModelsResult> {
    try {
      const resp = await httpClient.scanProviderModels(providerUuid, modelType);
      return {
        models: resp.models,
        debug: resp.debug,
      };
    } catch (err) {
      toast.error(t('models.getModelListError') + (err as CustomApiError).msg);
      return { models: [] };
    }
  }

  async function handleAddScannedModels(
    providerUuid: string,
    modelType: ModelType,
    models: SelectedScannedModel[],
  ) {
    if (models.length === 0) return;

    setIsSubmitting(true);
    try {
      for (const item of models) {
        const effectiveType = item.model.type || modelType;
        if (effectiveType === 'llm') {
          await httpClient.createProviderLLMModel({
            name: item.model.name,
            provider_uuid: providerUuid,
            abilities: item.abilities,
            reasoning_config: DEFAULT_REASONING_CONFIG,
            context_length: item.model.context_length ?? null,
            extra_args: {},
          } as never);
        } else if (effectiveType === 'embedding') {
          await httpClient.createProviderEmbeddingModel({
            name: item.model.name,
            provider_uuid: providerUuid,
            extra_args: {},
          } as never);
        } else if (effectiveType === 'rerank') {
          await httpClient.createProviderRerankModel({
            name: item.model.name,
            provider_uuid: providerUuid,
            extra_args: {},
          } as never);
        } else if (effectiveType === 'asr') {
          await httpClient.createProviderASRModel({
            name: item.model.name,
            provider_uuid: providerUuid,
            extra_args: {},
          } as never);
        } else {
          await httpClient.createProviderTTSModel({
            name: item.model.name,
            provider_uuid: providerUuid,
            extra_args: {},
          } as never);
        }
      }
      setAddModelPopoverOpen(null);
      loadProviderModels(providerUuid, true);
      loadProviders();
      toast.success(
        t('models.addSelectedModelsSuccess', { count: models.length }),
      );
    } catch (err) {
      toast.error(t('models.createError') + (err as CustomApiError).msg);
    } finally {
      setIsSubmitting(false);
    }
  }

  async function handleUpdateModel(
    providerUuid: string,
    modelId: string,
    modelType: ModelType,
    name: string,
    abilities: string[],
    extraArgs: ExtraArg[],
    reasoningConfig: ReasoningConfig,
    contextLength?: number | null,
  ) {
    if (!name.trim()) {
      toast.error(t('models.modelNameRequired'));
      return;
    }
    setIsSubmitting(true);
    try {
      const extraArgsObj = convertExtraArgsToObject(extraArgs);

      if (modelType === 'llm') {
        await httpClient.updateProviderLLMModel(modelId, {
          name,
          provider_uuid: providerUuid,
          abilities,
          reasoning_config: reasoningConfig,
          context_length: parseContextLength(
            contextLength,
            t('models.contextLengthInvalid'),
          ),
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'embedding') {
        await httpClient.updateProviderEmbeddingModel(modelId, {
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'rerank') {
        await httpClient.updateProviderRerankModel(modelId, {
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'asr') {
        await httpClient.updateProviderASRModel(modelId, {
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      } else {
        await httpClient.updateProviderTTSModel(modelId, {
          name,
          provider_uuid: providerUuid,
          extra_args: extraArgsObj,
        } as never);
      }
      setEditModelPopoverOpen(null);
      loadProviderModels(providerUuid, true);
      loadProviders();
    } catch (err) {
      toast.error(t('models.saveError') + (err as Error).message);
    } finally {
      setIsSubmitting(false);
    }
  }

  async function handleDeleteModel(
    providerUuid: string,
    modelId: string,
    modelType: ModelType,
  ) {
    try {
      if (modelType === 'llm') {
        await httpClient.deleteProviderLLMModel(modelId);
      } else if (modelType === 'embedding') {
        await httpClient.deleteProviderEmbeddingModel(modelId);
      } else if (modelType === 'rerank') {
        await httpClient.deleteProviderRerankModel(modelId);
      } else if (modelType === 'asr') {
        await httpClient.deleteProviderASRModel(modelId);
      } else {
        await httpClient.deleteProviderTTSModel(modelId);
      }
      toast.success(t('models.deleteSuccess'));
      loadProviderModels(providerUuid, true);
      loadProviders();
    } catch (err) {
      toast.error(t('models.deleteError') + (err as Error).message);
    }
  }

  async function handleTestModel(
    providerUuid: string,
    name: string,
    modelType: ModelType,
    abilities: string[],
    extraArgs: ExtraArg[],
    reasoningConfig: ReasoningConfig,
  ) {
    setIsTesting(true);
    setTestResult(null);
    const startTime = Date.now();
    try {
      const extraArgsObj = convertExtraArgsToObject(extraArgs);

      // Get the provider info
      const provider = providers.find((p) => p.uuid === providerUuid);
      const providerData = {
        uuid: providerUuid,
        requester: provider?.requester || '',
        base_url: provider?.base_url || '',
        api_keys: provider?.api_keys || [],
      };

      if (modelType === 'llm') {
        await httpClient.testLLMModel('_', {
          uuid: '',
          name,
          provider_uuid: providerUuid,
          provider: providerData,
          abilities,
          reasoning_config: reasoningConfig,
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'embedding') {
        await httpClient.testEmbeddingModel('_', {
          uuid: '',
          name,
          provider_uuid: providerUuid,
          provider: providerData,
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'rerank') {
        await httpClient.testRerankModel('_', {
          uuid: '',
          name,
          provider_uuid: providerUuid,
          provider: providerData,
          extra_args: extraArgsObj,
        } as never);
      } else if (modelType === 'asr') {
        await httpClient.testASRModel('_', {
          uuid: '',
          name,
          provider_uuid: providerUuid,
          provider: providerData,
          extra_args: extraArgsObj,
        } as never);
      } else {
        await httpClient.testTTSModel('_', {
          uuid: '',
          name,
          provider_uuid: providerUuid,
          provider: providerData,
          extra_args: extraArgsObj,
        } as never);
      }
      const duration = Date.now() - startTime;
      setTestResult({ success: true, duration });
    } catch (err) {
      console.error('Failed to test model', err);
      const message = (err as CustomApiError).msg || t('models.testError');
      toast.error(t('models.testError') + ': ' + message);
      setTestResult({ success: false, message });
    } finally {
      setIsTesting(false);
    }
  }

  function handleFormClose() {
    setProviderFormOpen(false);
    loadProviders();
    // Refresh expanded providers
    expandedProviders.forEach((uuid) => loadProviderModels(uuid));
  }

  async function handleProviderDeleted(providerUuid: string) {
    setProviders((prev) =>
      prev.filter((provider) => provider.uuid !== providerUuid),
    );
    setProviderModels((prev) => {
      const next = { ...prev };
      delete next[providerUuid];
      return next;
    });
    setExpandedProviders((prev) => {
      const next = new Set(prev);
      next.delete(providerUuid);
      return next;
    });
    await Promise.all([
      loadProviders(),
      ...Array.from(expandedProviders)
        .filter((uuid) => uuid !== providerUuid)
        .map((uuid) => loadProviderModels(uuid)),
    ]);
    setProviderFormOpen(false);
  }

  function renderProviderCard(
    provider: ModelProvider,
    isLangBotModels: boolean = false,
  ) {
    return (
      <ProviderCard
        key={provider.uuid}
        provider={provider}
        canManage={canManage}
        isLangBotModels={isLangBotModels}
        supportTypes={requesterSupportTypes[provider.requester]}
        isExpanded={expandedProviders.has(provider.uuid)}
        isLoading={loadingProviders.has(provider.uuid)}
        models={providerModels[provider.uuid]}
        isWorkspaceOwner={currentWorkspace?.membership.role === 'owner'}
        ownerSpaceBound={spaceBilling?.owner_space_bound ?? false}
        spaceCredits={spaceBilling?.credits ?? null}
        modelMetadata={langbotModelMetadata}
        modelAvailabilityLoaded={langbotModelAvailabilityLoaded}
        addModelPopoverOpen={addModelPopoverOpen}
        editModelPopoverOpen={editModelPopoverOpen}
        deleteConfirmOpen={deleteConfirmOpen}
        onToggle={() => toggleProvider(provider.uuid)}
        onEditProvider={() => handleEditProvider(provider.uuid)}
        onDeleteProvider={() => handleDeleteProvider(provider.uuid)}
        onSpaceLogin={handleSpaceLogin}
        onOpenAddModel={() => setAddModelPopoverOpen(provider.uuid)}
        onCloseAddModel={() => setAddModelPopoverOpen(null)}
        onAddModel={(
          modelType,
          name,
          abilities,
          extraArgs,
          reasoningConfig,
          contextLength,
        ) =>
          handleAddModel(
            provider.uuid,
            modelType,
            name,
            abilities,
            extraArgs,
            reasoningConfig,
            contextLength,
          )
        }
        onScanModels={(modelType) => handleScanModels(provider.uuid, modelType)}
        onAddScannedModels={(modelType, models) =>
          handleAddScannedModels(provider.uuid, modelType, models)
        }
        onOpenEditModel={(modelId) => setEditModelPopoverOpen(modelId)}
        onCloseEditModel={() => setEditModelPopoverOpen(null)}
        onUpdateModel={(
          modelId,
          modelType,
          name,
          abilities,
          extraArgs,
          reasoningConfig,
          contextLength,
        ) =>
          handleUpdateModel(
            provider.uuid,
            modelId,
            modelType,
            name,
            abilities,
            extraArgs,
            reasoningConfig,
            contextLength,
          )
        }
        onOpenDeleteConfirm={(modelId) => setDeleteConfirmOpen(modelId)}
        onCloseDeleteConfirm={() => setDeleteConfirmOpen(null)}
        onDeleteModel={(modelId, modelType) =>
          handleDeleteModel(provider.uuid, modelId, modelType)
        }
        onTestModel={(name, modelType, abilities, extraArgs, reasoningConfig) =>
          handleTestModel(
            provider.uuid,
            name,
            modelType,
            abilities,
            extraArgs,
            reasoningConfig,
          )
        }
        isSubmitting={isSubmitting}
        isTesting={isTesting}
        testResult={testResult}
        onResetTestResult={() => setTestResult(null)}
      />
    );
  }

  return (
    <>
      <PanelBody>
        {/* LangBot Models (Space) provider card is intentionally pinned to the
            top, above the "add custom provider" action row. */}
        {langbotProvider && renderProviderCard(langbotProvider, true)}

        {/* Custom providers: a heading with its action, below the pinned card by design. */}
        <div className="mb-2 flex flex-wrap items-end justify-between gap-2 px-1">
          <div className="min-w-0 space-y-0.5">
            <h3 className="text-sm font-semibold">
              {t('models.customProviders')}
            </h3>
            <p className="text-xs text-muted-foreground">
              {otherProviders.length === 0
                ? t(
                    systemInfo.disable_models_service
                      ? 'models.addProviderHintSimple'
                      : 'models.addProviderHint',
                  )
                : t('models.providerCount', { count: otherProviders.length })}
            </p>
          </div>
          {canManage && (
            <Button size="sm" variant="outline" onClick={handleCreateProvider}>
              <Plus className="size-4" />
              {t('models.addProvider')}
            </Button>
          )}
        </div>

        {otherProviders.length === 0 ? (
          <div className="rounded-lg border bg-card">
            <SettingsEmpty icon={<Boxes />}>
              {t('models.noProviders')}
            </SettingsEmpty>
          </div>
        ) : (
          otherProviders.map((p) => renderProviderCard(p))
        )}
      </PanelBody>

      <Dialog
        open={providerFormOpen}
        onOpenChange={(open) => {
          if (!open) handleFormClose();
          else setProviderFormOpen(true);
        }}
      >
        <DialogContent className="w-full max-w-[calc(100%-2rem)] max-h-[calc(100dvh-2rem)] overflow-y-auto p-4 sm:max-w-[600px] sm:p-6">
          <DialogHeader>
            <DialogTitle>
              {editingProviderId
                ? t('models.editProvider')
                : t('models.addProvider')}
            </DialogTitle>
          </DialogHeader>
          {providerFormOpen && (
            <ProviderForm
              key={editingProviderId || 'new'}
              providerId={editingProviderId || undefined}
              onFormSubmit={handleFormClose}
              onFormCancel={handleFormClose}
              onProviderDeleted={canManage ? handleProviderDeleted : undefined}
            />
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
