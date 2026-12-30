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
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { Alert, AlertTitle, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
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
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import KBRetrieveGeneric from '@/app/home/knowledge/components/kb-retrieve/KBRetrieveGeneric';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useTranslation } from 'react-i18next';
import type {
  KnowledgeBase,
  KnowledgeBaseFile,
} from '@/app/infra/entities/api';
import { knowledgeErrorMessage } from './knowledge-error';
import { toast } from 'sonner';
import {
  type LucideIcon,
  AlertTriangle,
  Loader2,
  Search,
  Settings2,
  Trash2,
  X,
} from 'lucide-react';
import { useCurrentWorkspace } from '@/app/infra/http';

function KnowledgeHeaderAction({
  label,
  icon: Icon,
  disabled,
  onClick,
}: {
  label: string;
  icon: LucideIcon;
  disabled?: boolean;
  onClick: () => void;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="size-8 px-0 text-muted-foreground hover:text-foreground xl:w-auto xl:max-w-56 xl:px-3"
          aria-label={label}
          disabled={disabled}
          onClick={onClick}
        >
          <Icon className="size-4" aria-hidden="true" />
          <span className="hidden min-w-0 truncate xl:block">{label}</span>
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
        <DialogHeader className="flex-row items-center justify-between text-start gap-4 px-5 pt-4 pb-1 sm:px-6">
          <DialogTitle className="leading-snug wrap-anywhere">
            {title}
          </DialogTitle>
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
        <div className="min-h-0 overflow-y-auto overscroll-contain px-5 py-4 sm:px-6">
          {children}
        </div>
        {footer && (
          <DialogFooter className="border-t border-border/70 px-5 py-4 sm:px-6">
            {footer}
          </DialogFooter>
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
  const {
    refreshKnowledgeBases,
    knowledgeBases,
    plugins,
    setDetailEntityName,
  } = useSidebarData();

  const [engineUnavailable, setEngineUnavailable] = useState(false);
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
  const [searchParams, setSearchParams] = useSearchParams();
  // Keep existing ?tab=settings links working without a separate tab bar.
  const overlay = searchParams.get('tab');
  const opener = useRef<HTMLElement | null>(null);

  function openOverlay(panel: 'settings' | 'retrieve') {
    opener.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    const next = new URLSearchParams(searchParams);
    next.set('tab', panel);
    setSearchParams(next, { replace: true });
  }

  function dismissOverlay() {
    const next = new URLSearchParams(searchParams);
    next.delete('tab');
    setSearchParams(next, { replace: true });
  }
  const restoreFocus = () => opener.current?.focus({ preventScroll: true });
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [formSaving, setFormSaving] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [formDirty, setFormDirty] = useState(false);
  useUnsavedChanges(formDirty && !engineUnavailable);

  const loadKbInfo = useCallback(
    async (kbId: string) => {
      setLoadFailed(false);
      try {
        const resp = await httpClient.getKnowledgeBase(kbId);
        const { base } = resp;
        const pluginId = base.knowledge_engine_plugin_id;
        let engine = base.knowledge_engine;
        // Core returns a placeholder with no capabilities for missing plugins.
        // A registered retrieval-only engine may also have no capabilities.
        if (
          pluginId &&
          (engine?.plugin_id !== pluginId || !engine.capabilities?.length)
        ) {
          const catalog = await httpClient
            .getKnowledgeEngines()
            .catch((error) => {
              // Drafts need the catalog to load their form. Existing documents
              // remain readable even if the catalog is temporarily unavailable.
              if (base.initialized === false) throw error;
              return null;
            });
          engine = catalog?.engines.find((item) => item.plugin_id === pluginId);
        }
        setEngineUnavailable(
          !engine ||
            !pluginId ||
            (pluginId === 'langbot-team/LangRAG' &&
              !engine.capabilities.includes('doc_ingestion')),
        );
        setKbInfo({ ...base, knowledge_engine: engine });
      } catch (e) {
        setLoadFailed(true);
        console.error('Failed to load KB info:', e);
        toast.error(
          t('knowledge.loadKnowledgeBaseFailed') +
            (knowledgeErrorMessage(e) || t('common.error')),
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
    if (deleting) return;
    setDeleting(true);
    try {
      await httpClient.deleteKnowledgeBase(id);
      setShowDeleteConfirm(false);
      handleKbDeleted();
    } catch (e) {
      toast.error(
        t('knowledge.deleteKnowledgeBaseFailed') +
          (knowledgeErrorMessage(e) || t('common.error')),
      );
    } finally {
      setDeleting(false);
    }
  }

  const retrieveFunction = async (kbId: string, query: string) => {
    return await httpClient.retrieveKnowledgeBase(kbId, query);
  };

  // ==================== Create Mode ====================
  if (isCreateMode) {
    return (
      <div className="h-full min-w-0 overflow-y-auto">
        <KBForm
          onNewKbCreated={handleNewKbCreated}
          onKbUpdated={handleKbUpdated}
        />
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
  const installedEngine = plugins.find(
    (item) => item.id === kbInfo.knowledge_engine_plugin_id,
  );
  const engineWarning = engineUnavailable && (
    <Alert className="mb-3 shrink-0 rounded-(--lb-radius-card) border-transparent bg-amber-500/10 text-amber-950 dark:text-amber-100">
      <AlertTriangle aria-hidden="true" />
      <AlertTitle className="line-clamp-none font-semibold text-balance wrap-anywhere">
        {t('knowledge.engineUnavailable', {
          engine:
            installedEngine?.name ||
            kbInfo.knowledge_engine_plugin_id ||
            t('knowledge.unknownEngine'),
        })}
      </AlertTitle>
      <AlertDescription className="flex flex-wrap items-center gap-x-4 gap-y-1 text-current">
        <span>{t('knowledge.engineRecovery')}</span>
        <span className="flex gap-3 font-medium">
          {canManage && (
            <Link
              to={
                installedEngine
                  ? `/home/extensions?id=${encodeURIComponent(installedEngine.id)}`
                  : '/home/add-extension'
              }
              className="underline underline-offset-4"
            >
              {installedEngine
                ? t('market.viewDetails')
                : t('sidebar.pluginMarket')}
            </Link>
          )}
          <button
            type="button"
            className="underline underline-offset-4"
            onClick={() => setLoadAttempt((n) => n + 1)}
          >
            {t('common.refresh')}
          </button>
        </span>
      </AlertDescription>
    </Alert>
  );
  const saveSettings = canManage && (
    <Button
      type="submit"
      size="sm"
      form="kb-form"
      disabled={engineUnavailable || !formDirty || formSaving}
      data-guide="knowledge-config-save"
    >
      {formSaving && <Loader2 className="animate-spin" aria-hidden="true" />}
      {t(formSaving ? 'common.saving' : 'common.save')}
    </Button>
  );

  function settingsFrame(form: ReactNode) {
    const deleteAction = canManage && (
      <Button
        type="button"
        size="sm"
        variant="ghost"
        aria-label={t('knowledge.deleteKbAction')}
        className="me-auto h-auto min-h-8 min-w-0 shrink text-start whitespace-normal wrap-anywhere text-destructive hover:bg-destructive/10 hover:text-destructive"
        disabled={formSaving}
        onClick={() => setShowDeleteConfirm(true)}
      >
        <Trash2 aria-hidden="true" className="size-4" />
        <span className="max-[380px]:hidden">
          {t('knowledge.deleteKbAction')}
        </span>
        <span className="min-[380px]:hidden">{t('common.delete')}</span>
      </Button>
    );
    const contents = (
      <div className="space-y-6">
        {!isDraft && engineWarning}
        <fieldset
          className="min-w-0"
          disabled={!canManage || engineUnavailable}
        >
          {form}
        </fieldset>

        {isDraft && deleteAction}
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
      disabled={engineUnavailable}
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

  const libraryActions = (
    <>
      {hasDocuments && (
        <KnowledgeHeaderAction
          label={t('knowledge.retrieve')}
          icon={Search}
          disabled={engineUnavailable}
          onClick={() => openOverlay('retrieve')}
        />
      )}
      <KnowledgeHeaderAction
        label={t('knowledge.librarySettings')}
        icon={Settings2}
        onClick={() => openOverlay('settings')}
      />
    </>
  );

  return (
    <>
      <div className="flex h-full min-w-0 flex-col">
        {header &&
          createPortal(isDraft ? saveSettings : libraryActions, header)}

        {engineWarning}
        {(isDraft || overlay === 'settings' || formDirty || formSaving) && (
          <KBForm
            initKbId={id}
            engineUnavailable={engineUnavailable}
            onNewKbCreated={handleNewKbCreated}
            onKbUpdated={handleKbUpdated}
            onSavingChange={setFormSaving}
            onDirtyChange={setFormDirty}
            guideEnabled={
              canManage &&
              !engineUnavailable &&
              (isDraft || overlay === 'settings')
            }
            renderFrame={settingsFrame}
          />
        )}

        {!isDraft && hasDocuments && currentWorkspace && (
          <div className="min-h-0 flex-1 overflow-hidden">
            <KBDoc
              key={currentWorkspace.workspace.uuid + ':' + id}
              supportsDocuments={
                isLangRAG &&
                ['full_text', 'hybrid'].includes(kbInfo.retrieval_mode ?? '')
              }
              kbId={id}
              workspaceUuid={currentWorkspace.workspace.uuid}
              selection={selection}
              onSelect={(id) => setSelection(id ? { id } : null)}
              onFiles={setFiles}
              canManage={canManage}
              isLangRAG={isLangRAG}
              ragEngine={kbInfo.knowledge_engine}
              mode={kbInfo.retrieval_mode}
              onRetrieve={
                engineUnavailable ? undefined : () => openOverlay('retrieve')
              }
            />
          </div>
        )}
        {!isDraft && !hasDocuments && (
          <section className="mx-auto min-h-0 w-full max-w-3xl flex-1 space-y-5 overflow-y-auto px-1 py-6 sm:px-5">
            <h1 className="text-[26px] font-semibold tracking-tight wrap-anywhere">
              {kbInfo.name}
            </h1>
            <h2 className="text-base font-semibold">
              {t('knowledge.retrieve')}
            </h2>
            {retrieve}
          </section>
        )}
        {!isDraft &&
          !engineUnavailable &&
          hasDocuments &&
          overlay === 'retrieve' && (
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
      <Dialog
        open={showDeleteConfirm}
        onOpenChange={(next) => !deleting && setShowDeleteConfirm(next)}
      >
        <DialogContent
          hideCloseButton={deleting}
          className="max-h-[90dvh] grid-cols-[minmax(0,1fr)] overflow-y-auto"
        >
          <DialogHeader className="text-start">
            <DialogTitle className="pe-5 leading-snug">
              {t('common.confirmDelete')}
            </DialogTitle>
            <DialogDescription>
              {t('knowledge.deleteKnowledgeBaseConfirmation')}
            </DialogDescription>
          </DialogHeader>
          <p className="max-h-24 overflow-auto rounded-(--lb-radius-button) bg-muted px-3 py-2 text-sm font-medium wrap-anywhere">
            {kbInfo?.name}
          </p>
          <DialogFooter>
            <Button
              variant="outline"
              disabled={deleting}
              onClick={() => setShowDeleteConfirm(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={confirmDelete}
              disabled={deleting}
            >
              {deleting && <Loader2 className="animate-spin" aria-hidden />}
              {t('common.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
