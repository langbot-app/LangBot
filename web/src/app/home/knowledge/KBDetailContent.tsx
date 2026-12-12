import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import EntityLoadState from '@/components/EntityLoadState';
import {
  type ReactNode,
  useState,
  useEffect,
  useCallback,
  useContext,
  useRef,
} from 'react';
import { createPortal } from 'react-dom';
import { PageHeaderContext } from '@/app/home/components/app-shell/shell-bar';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { useNavigate } from 'react-router-dom';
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
  DialogClose,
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
import type {
  KnowledgeBase,
  KnowledgeBaseFile,
} from '@/app/infra/entities/api';
import { CustomApiError } from '@/app/infra/entities/common';
import { toast } from 'sonner';
import { type LucideIcon, Search, Settings2, Trash2, X } from 'lucide-react';
import { useCurrentWorkspace } from '@/app/infra/http';

function HeaderAction({
  label,
  icon: Icon,
  onClick,
}: {
  label: string;
  icon: LucideIcon;
  onClick: () => void;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-8 text-muted-foreground hover:text-foreground"
          aria-label={label}
          onClick={onClick}
        >
          <Icon className="size-4" aria-hidden="true" />
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  );
}

function KnowledgeDialog({
  title,
  open,
  onDismiss,
  onReturnFocus,
  footer,
  children,
}: {
  title: string;
  open: boolean;
  onDismiss: () => void;
  onReturnFocus: () => void;
  footer?: ReactNode;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) onDismiss();
      }}
    >
      <DialogContent
        hideCloseButton
        className="flex max-h-[85dvh] min-h-0 flex-col gap-0 overflow-hidden p-0 sm:max-w-3xl"
        aria-describedby={undefined}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          onReturnFocus();
        }}
      >
        <DialogHeader className="flex-row items-center justify-between gap-4 border-b px-5 py-3">
          <DialogTitle>{title}</DialogTitle>
          <DialogClose asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={t('common.close')}
            >
              <X className="size-4" aria-hidden="true" />
            </Button>
          </DialogClose>
        </DialogHeader>
        <div className="min-h-0 overflow-y-auto overscroll-contain p-5">
          {children}
        </div>
        {footer && (
          <DialogFooter className="border-t px-5 py-3">{footer}</DialogFooter>
        )}
      </DialogContent>
    </Dialog>
  );
}

export default function KBDetailContent({ id }: { id: string }) {
  const isCreateMode = id === 'new';
  const navigate = useNavigate();
  const header = useContext(PageHeaderContext);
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

  const [files, setFiles] = useState<KnowledgeBaseFile[]>([]);
  const sourceJump = useRef(0);
  const [selection, setSelection] = useState<{
    id: string;
    page?: number;
    passage?: string;
    jump?: number;
  } | null>(null);
  const [overlay, setOverlay] = useState<'settings' | 'retrieve' | null>(null);
  const opener = useRef<HTMLElement | null>(null);

  function openOverlay(panel: 'settings' | 'retrieve') {
    opener.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    setOverlay(panel);
  }

  const dismissOverlay = () => setOverlay(null);
  const restoreFocus = () => opener.current?.focus({ preventScroll: true });
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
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

  // Load KB info for determining capabilities (e.g. doc_ingestion)
  useEffect(() => {
    if (!isCreateMode) {
      loadKbInfo(id);
    }
  }, [id, isCreateMode, loadKbInfo, loadAttempt]);

  const isLangRAG =
    kbInfo?.knowledge_engine_plugin_id === 'langbot-team/LangRAG';
  const hasDocuments =
    kbInfo?.knowledge_engine?.capabilities?.includes('doc_ingestion') ||
    isLangRAG;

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
            <Button
              type="submit"
              form="kb-form"
              disabled={formSaving}
              data-guide="knowledge-submit"
            >
              {t(formSaving ? 'common.saving' : 'common.save')}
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

  const isDraft = kbInfo.initialized === false;
  const searchType =
    kbInfo.retrieval_mode === 'full_text'
      ? 'full_text'
      : (kbInfo.retrieval_settings?.search_type ?? kbInfo.retrieval_mode);
  const saveSettings = canManage && (
    <Button
      type="submit"
      size="sm"
      form="kb-form"
      disabled={!formDirty || formSaving}
      data-guide="knowledge-config-save"
    >
      {t(formSaving ? 'common.saving' : 'common.save')}
    </Button>
  );

  function settingsFrame(form: ReactNode) {
    const deleteAction = canManage && isLangRAG && (
      <Button
        type="button"
        size="sm"
        variant="ghost"
        className="me-auto text-muted-foreground hover:text-destructive"
        onClick={() => setShowDeleteConfirm(true)}
      >
        <Trash2 aria-hidden="true" className="size-4" />
        {t('knowledge.deleteKbAction')}
      </Button>
    );
    const contents = (
      <div className="space-y-6">
        <fieldset className="min-w-0" disabled={!canManage}>
          {form}
        </fieldset>

        {isDraft && deleteAction}
        {canManage && !isLangRAG && (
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
    );
    if (isDraft)
      return (
        <div className="mx-auto w-full max-w-3xl flex-1 overflow-y-auto pb-8">
          {contents}
        </div>
      );
    return (
      <KnowledgeDialog
        title={t('knowledge.librarySettings')}
        open={overlay === 'settings'}
        onDismiss={dismissOverlay}
        onReturnFocus={restoreFocus}
        footer={
          canManage && (
            <div className="flex w-full items-center justify-end gap-2">
              {deleteAction}
              {saveSettings}
            </div>
          )
        }
      >
        {contents}
      </KnowledgeDialog>
    );
  }

  const retrieve = (
    <KBRetrieveGeneric
      kbId={id}
      retrieveFunction={retrieveFunction}
      files={files}
      showDistance={searchType !== 'full_text' && searchType !== 'hybrid'}
      onOpenSource={(fileId, page, passage) => {
        setSelection({
          id: fileId,
          page,
          passage: page ? undefined : passage,
          jump: ++sourceJump.current,
        });
        dismissOverlay();
      }}
    />
  );

  const settingsButton = (
    <HeaderAction
      label={t('knowledge.librarySettings')}
      icon={Settings2}
      onClick={() => openOverlay('settings')}
    />
  );

  return (
    <>
      <div className="flex h-full flex-col">
        {header &&
          (isDraft || !hasDocuments) &&
          createPortal(isDraft ? saveSettings : settingsButton, header)}

        {(isDraft || overlay === 'settings' || formDirty || formSaving) && (
          <KBForm
            initKbId={id}
            onNewKbCreated={handleNewKbCreated}
            onKbUpdated={handleKbUpdated}
            onSavingChange={setFormSaving}
            onDirtyChange={setFormDirty}
            guideEnabled={canManage}
            renderFrame={settingsFrame}
          />
        )}

        {!isDraft && hasDocuments && currentWorkspace && (
          <div className="min-h-0 flex-1 overflow-hidden">
            <KBDoc
              key={currentWorkspace.workspace.uuid + ':' + id}
              kbName={kbInfo.name}
              libraryActions={
                <>
                  <HeaderAction
                    label={t('knowledge.retrieve')}
                    icon={Search}
                    onClick={() => openOverlay('retrieve')}
                  />
                  {settingsButton}
                </>
              }
              supportsDocuments={
                isLangRAG &&
                ['full_text', 'hybrid', 'vector'].includes(
                  kbInfo.retrieval_mode ?? '',
                )
              }
              kbId={id}
              workspaceUuid={currentWorkspace.workspace.uuid}
              selection={selection}
              onSelect={(id) => setSelection(id ? { id } : null)}
              onFiles={setFiles}
              canManage={canManage}
              isLangRAG={isLangRAG}
              ragEngineName={kbInfo.knowledge_engine?.name}
              ragEngineCapabilities={kbInfo.knowledge_engine?.capabilities}
              onRetrieve={() => openOverlay('retrieve')}
            />
          </div>
        )}
        {!isDraft && !hasDocuments && (
          <div className="min-h-0 flex-1 overflow-y-auto">{retrieve}</div>
        )}
        {overlay === 'retrieve' && (
          <KnowledgeDialog
            title={t('knowledge.retrieve')}
            open
            onDismiss={dismissOverlay}
            onReturnFocus={restoreFocus}
          >
            {retrieve}
          </KnowledgeDialog>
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
    </>
  );
}
