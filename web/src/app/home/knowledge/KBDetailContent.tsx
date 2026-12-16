import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import EntityLoadState from '@/components/EntityLoadState';
import { useState, useEffect, useCallback, useRef } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import KBForm from '@/app/home/knowledge/components/kb-form/KBForm';
import { EngineIcon } from '@/app/home/knowledge/components/kb-form/EngineSummary';
import KBDoc from '@/app/home/knowledge/components/kb-docs/KBDoc';
import KBRetrieveGeneric from '@/app/home/knowledge/components/kb-retrieve/KBRetrieveGeneric';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useTranslation } from 'react-i18next';
import type {
  KnowledgeBase,
  KnowledgeBaseFile,
} from '@/app/infra/entities/api';
import { CustomApiError } from '@/app/infra/entities/common';
import { toast } from 'sonner';
import { FolderOpen, Loader2, Search, Settings, Trash2 } from 'lucide-react';
import { useCurrentWorkspace } from '@/app/infra/http';
import { extractI18nObject } from '@/i18n/I18nProvider';
import EntityBasicInfoDialog, {
  EntityBasicInfoValues,
} from '@/app/home/components/entity-basic-info/EntityBasicInfoDialog';
import EntityTitleEditButton from '@/app/home/components/entity-basic-info/EntityTitleEditButton';

const LANGRAG_PLUGIN_ID = 'langbot-team/LangRAG';
type DetailTab = 'documents' | 'settings';

export default function KBDetailContent({ id }: { id: string }) {
  const isCreateMode = id === 'new';
  const navigate = useNavigate();
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const canManage =
    currentWorkspace?.permissions.includes('resource.manage') ?? false;
  const { refreshKnowledgeBases, knowledgeBases, setDetailEntityName } =
    useSidebarData();

  const [kbInfo, setKbInfo] = useState<KnowledgeBase | null>(null);

  // Set breadcrumb entity name
  useEffect(() => {
    if (isCreateMode) {
      setDetailEntityName(t('knowledge.createKnowledgeBase'));
    } else {
      const kb = knowledgeBases.find((k) => k.id === id);
      setDetailEntityName(kbInfo?.name ?? kb?.name ?? id);
    }
    return () => setDetailEntityName(null);
  }, [id, isCreateMode, kbInfo?.name, knowledgeBases, setDetailEntityName, t]);

  const [searchParams, setSearchParams] = useSearchParams();
  const [files, setFiles] = useState<KnowledgeBaseFile[]>([]);
  const sourceJump = useRef(0);
  const [selection, setSelection] = useState<{
    id: string;
    page?: number;
    passage?: string;
    jump?: number;
  } | null>(null);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [basicInfoOpen, setBasicInfoOpen] = useState(false);
  const [formSaving, setFormSaving] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [formDirty, setFormDirty] = useState(false);
  useUnsavedChanges(formDirty);

  const loadKbInfo = useCallback(
    async (kbId: string) => {
      setLoadFailed(false);
      try {
        const resp = await httpClient.getKnowledgeBase(kbId);
        setKbInfo(resp.base);
      } catch (e) {
        setLoadFailed(true);
        console.error('Failed to load KB info:', e);
        toast.error(
          t('knowledge.loadKnowledgeBaseFailed') + (e as CustomApiError).msg,
        );
      }
    },
    [t],
  );

  useEffect(() => {
    if (!isCreateMode) {
      loadKbInfo(id);
    }
  }, [id, isCreateMode, loadKbInfo, loadAttempt]);

  const isLangRAG = kbInfo?.knowledge_engine_plugin_id === LANGRAG_PLUGIN_ID;
  const isDraft = kbInfo?.initialized === false;
  // Engines without document ingestion (for example external connectors)
  // only offer retrieval; their content lives in the remote service.
  const hasDocuments =
    kbInfo?.knowledge_engine?.capabilities?.includes('doc_ingestion') ||
    isLangRAG;
  const availableTabs: DetailTab[] =
    hasDocuments && !isDraft ? ['documents', 'settings'] : ['settings'];
  // The tab lives in local state so a click shows at once; the URL only
  // mirrors it (router updates run in a transition and can lag behind).
  const [tabState, setTabState] = useState(() => ({
    kbId: id,
    tab: searchParams.get('tab') as DetailTab | null,
  }));
  if (tabState.kbId !== id)
    setTabState({ kbId: id, tab: searchParams.get('tab') as DetailTab | null });
  const requestedTab = tabState.kbId === id ? tabState.tab : null;
  const activeTab: DetailTab =
    requestedTab && availableTabs.includes(requestedTab)
      ? requestedTab
      : availableTabs[0];
  // Settings mount on first visit (they load model lists) and then stay
  // mounted so unsaved edits survive switching back to the documents.
  const [settingsOpenedFor, setSettingsOpenedFor] = useState<string | null>(
    null,
  );
  // Only count a visit once this base has loaded: until then the tab list,
  // and so the default tab, is not known yet.
  if (
    kbInfo?.uuid === id &&
    activeTab === 'settings' &&
    settingsOpenedFor !== id
  )
    setSettingsOpenedFor(id);
  const settingsMounted = activeTab === 'settings' || settingsOpenedFor === id;
  const setActiveTab = useCallback(
    (tab: string) => {
      setTabState({ kbId: id, tab: tab as DetailTab });
      setSearchParams(
        (previous) => {
          const next = new URLSearchParams(previous);
          next.set('tab', tab);
          return next;
        },
        { replace: true },
      );
    },
    [id, setSearchParams],
  );

  function handleKbDeleted() {
    refreshKnowledgeBases();
    navigate('/home/knowledge');
  }

  function handleNewKbCreated(newKbId: string) {
    refreshKnowledgeBases();
    navigate(`/home/knowledge?id=${encodeURIComponent(newKbId)}`);
  }

  function handleKbUpdated() {
    refreshKnowledgeBases();
    loadKbInfo(id);
  }

  async function saveBasicInfo(values: EntityBasicInfoValues) {
    try {
      await httpClient.updateKnowledgeBase(id, {
        name: values.name,
        description: values.description,
        emoji: values.emoji,
      });
      setKbInfo((current) => (current ? { ...current, ...values } : current));
      refreshKnowledgeBases();
      toast.success(t('knowledge.updateKnowledgeBaseSuccess'));
    } catch (error) {
      toast.error(
        t('knowledge.updateKnowledgeBaseFailed') +
          (error as CustomApiError).msg,
      );
      throw error;
    }
  }

  async function confirmDelete() {
    try {
      await httpClient.deleteKnowledgeBase(id);
      setShowDeleteConfirm(false);
      handleKbDeleted();
    } catch (e) {
      toast.error(
        t('knowledge.deleteKnowledgeBaseFailed') + (e as CustomApiError).msg,
      );
    }
  }

  const retrieveFunction = async (kbId: string, query: string) => {
    return await httpClient.retrieveKnowledgeBase(kbId, query);
  };

  // ==================== Create Mode ====================
  if (isCreateMode) {
    return (
      <div className="flex h-full min-w-0 flex-col">
        <div className="flex shrink-0 items-center justify-between pb-4">
          <h1 className="text-xl font-semibold">
            {t('knowledge.createKnowledgeBase')}
          </h1>
          {canManage && (
            <Button
              type="submit"
              form="kb-form"
              disabled={formSaving}
              data-guide="knowledge-submit"
            >
              {formSaving && (
                <Loader2 className="animate-spin" aria-hidden="true" />
              )}
              {t(formSaving ? 'common.saving' : 'common.save')}
            </Button>
          )}
        </div>

        <div className="min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden">
          <div className="mx-auto w-full min-w-0 max-w-7xl pb-8">
            <fieldset className="contents" disabled={!canManage}>
              <KBForm
                initKbId={undefined}
                onNewKbCreated={handleNewKbCreated}
                onKbUpdated={handleKbUpdated}
                onSavingChange={setFormSaving}
                guideEnabled={canManage}
              />
            </fieldset>
          </div>
        </div>
      </div>
    );
  }

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!kbInfo) return <EntityLoadState />;

  const searchType =
    kbInfo.retrieval_mode === 'full_text'
      ? 'full_text'
      : (kbInfo.retrieval_settings?.search_type ?? kbInfo.retrieval_mode);
  const engine = kbInfo.knowledge_engine;
  const engineName = engine?.name
    ? extractI18nObject(engine.name)
    : kbInfo.knowledge_engine_plugin_id || t('knowledge.unknownEngine');

  // Settings on the left, the retrieval test on the right, as on the MCP
  // server page: settings changes can be checked without leaving the page.
  const configuration = (
    <div className="flex h-full min-h-0 max-w-full flex-col gap-6 overflow-y-auto lg:flex-row lg:overflow-hidden">
      <div className="pb-6 lg:min-h-0 lg:w-[360px] lg:flex-shrink-0 lg:overflow-y-auto lg:overflow-x-hidden xl:w-[400px]">
        <fieldset className="min-w-0" disabled={!canManage}>
          <KBForm
            initKbId={id}
            onNewKbCreated={handleNewKbCreated}
            onKbUpdated={handleKbUpdated}
            onSavingChange={setFormSaving}
            onDirtyChange={setFormDirty}
            guideEnabled={canManage && activeTab === 'settings'}
          />
        </fieldset>
      </div>
      <div className="hidden w-px shrink-0 bg-border lg:block" />
      <section
        aria-labelledby="kb-retrieve-heading"
        className="min-w-0 flex-1 space-y-4 pb-6 lg:min-h-0 lg:overflow-y-auto lg:overflow-x-hidden"
      >
        <div>
          <h2 id="kb-retrieve-heading" className="text-base font-semibold">
            {t('knowledge.retrieve')}
          </h2>
          <p className="mt-1 text-sm text-muted-foreground">
            {t('knowledge.page.retrieveDescription')}
          </p>
        </div>
        {isDraft ? (
          <div className="flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed px-6 py-16 text-center">
            <Search
              className="size-8 text-muted-foreground/60"
              strokeWidth={1.5}
              aria-hidden="true"
            />
            <p className="text-sm text-muted-foreground">
              {t('knowledge.page.retrieveAfterSetup')}
            </p>
          </div>
        ) : (
          <KBRetrieveGeneric
            kbId={id}
            retrieveFunction={retrieveFunction}
            files={files}
            showDistance={searchType !== 'full_text' && searchType !== 'hybrid'}
            onOpenSource={
              hasDocuments
                ? (fileId, page, passage) => {
                    setSelection({
                      id: fileId,
                      page,
                      passage: page ? undefined : passage,
                      jump: ++sourceJump.current,
                    });
                    setActiveTab('documents');
                  }
                : undefined
            }
          />
        )}
      </section>
    </div>
  );

  // ==================== Edit Mode ====================
  return (
    <>
      <div className="flex h-full min-w-0 flex-col">
        {/* Header: title, engine and status, actions */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 pb-4">
          <div className="flex min-w-0 items-center gap-3">
            <div className="flex min-w-0 items-center gap-1">
              <h1 className="truncate text-xl font-semibold">
                <span className="me-2" aria-hidden="true">
                  {kbInfo.emoji || '📚'}
                </span>
                {kbInfo.name}
              </h1>
              {canManage && (
                <EntityTitleEditButton onClick={() => setBasicInfoOpen(true)} />
              )}
            </div>
            <Badge variant="outline" className="shrink-0 gap-1.5 text-[0.7rem]">
              <EngineIcon
                pluginId={kbInfo.knowledge_engine_plugin_id}
                className="size-3.5"
              />
              {engineName}
            </Badge>
            {isDraft && (
              <Badge status="pending" className="shrink-0 text-[0.7rem]">
                {t('knowledge.page.setupRequired')}
              </Badge>
            )}
          </div>
          {canManage && (
            <div className="flex shrink-0 items-center gap-2">
              <Button
                type="submit"
                form="kb-form"
                disabled={!formDirty || formSaving}
                className={activeTab !== 'settings' ? 'invisible' : ''}
                data-guide="knowledge-config-save"
              >
                {formSaving && (
                  <Loader2 className="animate-spin" aria-hidden="true" />
                )}
                {t(formSaving ? 'common.saving' : 'common.save')}
              </Button>
              <Button
                type="button"
                variant="destructive"
                onClick={() => setShowDeleteConfirm(true)}
              >
                <Trash2 className="size-4" />
                {t('common.delete')}
              </Button>
            </div>
          )}
        </div>

        {availableTabs.length === 1 ? (
          <div className="min-h-0 flex-1">{configuration}</div>
        ) : (
          <Tabs
            key={id}
            value={activeTab}
            onValueChange={setActiveTab}
            className="flex min-h-0 min-w-0 flex-1 flex-col"
          >
            <TabsList className="shrink-0">
              <TabsTrigger value="documents" className="gap-1.5">
                <FolderOpen className="size-3.5" />
                {t('knowledge.documents')}
              </TabsTrigger>
              <TabsTrigger value="settings" className="gap-1.5">
                <Settings className="size-3.5" />
                {t('knowledge.page.settings')}
              </TabsTrigger>
            </TabsList>

            {/* Both tabs stay mounted so unsaved document drafts and
                settings survive switching between them. */}
            {currentWorkspace && (
              <TabsContent
                value="documents"
                forceMount
                className="mt-4 min-h-0 flex-1 overflow-hidden rounded-xl border bg-card shadow-sm data-[state=inactive]:hidden"
              >
                <KBDoc
                  key={currentWorkspace.workspace.uuid + ':' + id}
                  supportsDocuments={
                    isLangRAG &&
                    ['full_text', 'hybrid', 'vector'].includes(
                      kbInfo.retrieval_mode ?? '',
                    )
                  }
                  kbId={id}
                  workspaceUuid={currentWorkspace.workspace.uuid}
                  selection={selection}
                  onSelect={(fileId) =>
                    setSelection(fileId ? { id: fileId } : null)
                  }
                  onFiles={setFiles}
                  canManage={canManage}
                  isLangRAG={isLangRAG}
                  ragEngineName={engine?.name}
                  ragEngineCapabilities={engine?.capabilities}
                  onRetrieve={() => setActiveTab('settings')}
                />
              </TabsContent>
            )}
            <TabsContent
              value="settings"
              forceMount
              className="mt-4 min-h-0 flex-1 data-[state=inactive]:hidden"
            >
              {settingsMounted && configuration}
            </TabsContent>
          </Tabs>
        )}
      </div>

      {/* Delete confirmation dialog */}
      <Dialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('common.confirmDelete')}</DialogTitle>
            <DialogDescription className="sr-only">
              {t('knowledge.deleteKnowledgeBaseConfirmation')}
            </DialogDescription>
          </DialogHeader>
          <div className="py-4">
            {t('knowledge.deleteKnowledgeBaseConfirmation')}
          </div>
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

      <EntityBasicInfoDialog
        open={basicInfoOpen}
        onOpenChange={setBasicInfoOpen}
        values={{
          name: kbInfo.name,
          description: kbInfo.description || '',
          emoji: kbInfo.emoji,
        }}
        defaultEmoji="📚"
        onSave={saveBasicInfo}
      />
    </>
  );
}
