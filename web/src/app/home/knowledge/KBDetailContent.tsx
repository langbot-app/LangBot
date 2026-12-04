import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import EntityLoadState from '@/components/EntityLoadState';
import { useState, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import KBForm from '@/app/home/knowledge/components/kb-form/KBForm';
import KBDoc from '@/app/home/knowledge/components/kb-docs/KBDoc';
import KBRetrieveGeneric from '@/app/home/knowledge/components/kb-retrieve/KBRetrieveGeneric';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useTranslation } from 'react-i18next';
import { KnowledgeBase } from '@/app/infra/entities/api';
import { CustomApiError } from '@/app/infra/entities/common';
import { toast } from 'sonner';
import { FileText, FolderOpen, Search, Trash2 } from 'lucide-react';
import { useCurrentWorkspace } from '@/app/infra/http';
import EntityBasicInfoDialog, {
  EntityBasicInfoValues,
} from '@/app/home/components/entity-basic-info/EntityBasicInfoDialog';
import EntityTitleEditButton from '@/app/home/components/entity-basic-info/EntityTitleEditButton';

export default function KBDetailContent({ id }: { id: string }) {
  const isCreateMode = id === 'new';
  const navigate = useNavigate();
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const canManage =
    currentWorkspace?.permissions.includes('resource.manage') ?? false;
  const { refreshKnowledgeBases, knowledgeBases, setDetailEntityName } =
    useSidebarData();

  // Set breadcrumb entity name
  useEffect(() => {
    if (isCreateMode) {
      setDetailEntityName(t('knowledge.createKnowledgeBase'));
    } else {
      const kb = knowledgeBases.find((k) => k.id === id);
      setDetailEntityName(kb?.name ?? id);
    }
    return () => setDetailEntityName(null);
  }, [id, isCreateMode, knowledgeBases, setDetailEntityName, t]);

  const [activeTab, setActiveTab] = useState('metadata');
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [showBasicInfoDialog, setShowBasicInfoDialog] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [kbInfo, setKbInfo] = useState<KnowledgeBase | null>(null);
  const [formDirty, setFormDirty] = useState(false);
  useUnsavedChanges(formDirty);
  const [formVersion, setFormVersion] = useState(0);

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

  // Load KB info for determining capabilities (e.g. doc_ingestion)
  useEffect(() => {
    if (!isCreateMode) {
      loadKbInfo(id);
    }
  }, [id, isCreateMode, loadKbInfo, loadAttempt]);

  const hasDocumentCapability = (): boolean => {
    if (!kbInfo || !kbInfo.knowledge_engine) return false;
    return (
      kbInfo.knowledge_engine.capabilities?.includes('doc_ingestion') ?? false
    );
  };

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

  async function handleBasicInfoSave(values: EntityBasicInfoValues) {
    if (!kbInfo) return;

    const updateData: KnowledgeBase = {
      name: values.name,
      description: values.description,
      emoji: values.emoji || '📚',
      knowledge_engine_plugin_id: kbInfo.knowledge_engine_plugin_id,
      creation_settings: kbInfo.creation_settings,
      retrieval_settings: kbInfo.retrieval_settings,
    };

    try {
      await httpClient.updateKnowledgeBase(id, updateData);
      setKbInfo({ ...kbInfo, ...updateData });
      setDetailEntityName(values.name);
      setFormDirty(false);
      setFormVersion((version) => version + 1);
      refreshKnowledgeBases();
      toast.success(t('knowledge.updateKnowledgeBaseSuccess'));
    } catch (err) {
      toast.error(
        t('knowledge.updateKnowledgeBaseFailed') + (err as CustomApiError).msg,
      );
      throw err;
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
      <div className="flex h-full flex-col">
        <div className="flex items-center justify-between pb-4 shrink-0">
          <h1 className="text-xl font-semibold">
            {t('knowledge.createKnowledgeBase')}
          </h1>
          {canManage && (
            <Button type="submit" form="kb-form" data-guide="knowledge-submit">
              {t('common.save')}
            </Button>
          )}
        </div>

        <div className="flex-1 overflow-y-auto min-h-0">
          <div className="mx-auto max-w-3xl pb-8">
            <fieldset className="contents" disabled={!canManage}>
              <KBForm
                initKbId={undefined}
                onNewKbCreated={handleNewKbCreated}
                onKbUpdated={handleKbUpdated}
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

  // ==================== Edit Mode ====================
  return (
    <>
      <div className="flex h-full flex-col">
        {/* Sticky Header: title + save button */}
        <div className="flex items-center justify-between pb-4 shrink-0">
          <div className="flex min-w-0 items-center gap-1">
            <h1 className="truncate text-xl font-semibold">
              {kbInfo
                ? `${kbInfo.emoji || '📚'} ${kbInfo.name}`
                : t('knowledge.editKnowledgeBase')}
            </h1>
            {canManage && kbInfo && (
              <EntityTitleEditButton
                onClick={() => setShowBasicInfoDialog(true)}
              />
            )}
          </div>
          {canManage && (
            <Button
              type="submit"
              form="kb-form"
              disabled={!formDirty}
              className={activeTab !== 'metadata' ? 'invisible' : ''}
              data-guide="knowledge-config-save"
            >
              {t('common.save')}
            </Button>
          )}
        </div>

        {/* Horizontal Tabs */}
        <Tabs
          key={id}
          value={activeTab}
          onValueChange={setActiveTab}
          className="flex flex-1 flex-col min-h-0"
        >
          <TabsList className="shrink-0">
            <TabsTrigger value="metadata" className="gap-1.5">
              <FileText className="size-3.5" />
              {t('knowledge.metadata')}
            </TabsTrigger>
            {kbInfo.initialized !== false && hasDocumentCapability() && (
              <TabsTrigger value="documents" className="gap-1.5">
                <FolderOpen className="size-3.5" />
                {t('knowledge.documents')}
              </TabsTrigger>
            )}
            {kbInfo.initialized !== false && (
              <TabsTrigger value="retrieve" className="gap-1.5">
                <Search className="size-3.5" />
                {t('knowledge.retrieve')}
              </TabsTrigger>
            )}
          </TabsList>

          {/* Tab: Metadata */}
          <TabsContent
            value="metadata"
            className="flex-1 min-h-0 overflow-y-auto mt-4"
          >
            <div className="mx-auto max-w-3xl space-y-6 pb-8">
              <fieldset className="min-w-0" disabled={!canManage}>
                <KBForm
                  key={`${id}-${formVersion}`}
                  initKbId={id}
                  onNewKbCreated={handleNewKbCreated}
                  onKbUpdated={handleKbUpdated}
                  onDirtyChange={setFormDirty}
                  guideEnabled={canManage}
                />
              </fieldset>

              {/* Danger Zone Card */}
              {canManage && (
                <Card className="border-destructive/50">
                  <CardHeader>
                    <CardTitle className="text-destructive">
                      {t('knowledge.dangerZone')}
                    </CardTitle>
                    <CardDescription>
                      {t('knowledge.dangerZoneDescription')}
                    </CardDescription>
                  </CardHeader>
                  <CardContent>
                    <div className="flex items-center justify-between">
                      <div className="space-y-1">
                        <p className="text-sm font-medium">
                          {t('knowledge.deleteKbAction')}
                        </p>
                        <p className="text-sm text-muted-foreground">
                          {t('knowledge.deleteKbHint')}
                        </p>
                      </div>
                      <Button
                        type="button"
                        variant="destructive"
                        size="sm"
                        onClick={() => setShowDeleteConfirm(true)}
                      >
                        <Trash2 className="size-4 mr-1.5" />
                        {t('common.delete')}
                      </Button>
                    </div>
                  </CardContent>
                </Card>
              )}
            </div>
          </TabsContent>

          {/* Tab: Documents */}
          {kbInfo.initialized !== false && hasDocumentCapability() && (
            <TabsContent
              value="documents"
              className="flex-1 min-h-0 overflow-y-auto mt-4"
            >
              <fieldset className="contents" disabled={!canManage}>
                <KBDoc
                  kbId={id}
                  ragEngineName={kbInfo?.knowledge_engine?.name}
                  ragEngineCapabilities={kbInfo?.knowledge_engine?.capabilities}
                />
              </fieldset>
            </TabsContent>
          )}

          {/* Tab: Retrieve */}
          {kbInfo.initialized !== false && (
            <TabsContent
              value="retrieve"
              className="flex-1 min-h-0 overflow-y-auto mt-4"
            >
              <KBRetrieveGeneric
                kbId={id}
                retrieveFunction={retrieveFunction}
              />
            </TabsContent>
          )}
        </Tabs>
      </div>

      {kbInfo && (
        <EntityBasicInfoDialog
          open={showBasicInfoDialog}
          onOpenChange={setShowBasicInfoDialog}
          values={{
            name: kbInfo.name,
            description: kbInfo.description,
            emoji: kbInfo.emoji,
          }}
          defaultEmoji="📚"
          onSave={handleBasicInfoSave}
        />
      )}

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
    </>
  );
}
