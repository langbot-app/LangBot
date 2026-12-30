import { useEffect, useEffectEvent, useRef, useState } from 'react';
import {
  FilePlus2,
  Files,
  Plus,
  Upload,
  Search,
  X,
  AlertCircle,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useBlocker } from 'react-router-dom';
import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import type { ReadingPosition } from './DocumentCanvas';
import { toast } from 'sonner';
import { backendClient } from '@/app/infra/http';
import type {
  KnowledgeBase,
  KnowledgeBaseFile,
  KnowledgeDocument,
  KnowledgeEngineInfo,
} from '@/app/infra/entities/api';
import { knowledgeErrorMessage } from '../../knowledge-error';
import EntityLoadState from '@/components/EntityLoadState';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import {
  Sheet,
  SheetContent,
  SheetTitle,
  SheetTrigger,
} from '@/components/ui/sheet';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import FileUploadZone from './FileUploadZone';
import DocumentPanel, { type DocumentDraft } from './DocumentPanel';
import DocumentTitle from './DocumentTitle';
import DocumentRow from './DocumentRow';
import DocumentDirectoryPane from './DocumentDirectoryPane';

export default function KBDoc({
  kbId,
  workspaceUuid,
  canManage,
  supportsDocuments,
  isLangRAG,
  ragEngine,
  mode,
  selection,
  onSelect,
  onFiles,
  onRetrieve,
}: {
  kbId: string;
  workspaceUuid: string;
  canManage: boolean;
  supportsDocuments: boolean;
  isLangRAG: boolean;
  ragEngine?: KnowledgeEngineInfo;
  mode?: KnowledgeBase['retrieval_mode'];
  selection: {
    id: string;
    page?: number;
    passage?: string;
    jump?: number;
  } | null;
  onSelect: (id: string | null) => void;
  onFiles: (files: KnowledgeBaseFile[]) => void;
  onRetrieve?: () => void;
}) {
  const { t } = useTranslation();
  const [files, setFiles] = useState<KnowledgeBaseFile[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [query, setQuery] = useState('');
  const [issuesOnly, setIssuesOnly] = useState(false);
  function clearFilters() {
    setQuery('');
    setIssuesOnly(false);
  }
  const [refresh, setRefresh] = useState(0);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [submittingFiles, setSubmittingFiles] = useState(false);
  const uploadTrigger = useRef<HTMLButtonElement>(null);
  const directoryTrigger = useRef<HTMLButtonElement>(null);
  const pendingUpload = useRef<{
    fileUuid?: string;
    previous: typeof selection;
  } | null>(null);
  const [directoryOpen, setDirectoryOpen] = useState(false);
  const [draftNames, setDraftNames] = useState<Record<string, string>>({});
  const nextDraft = useRef(0);
  const positions = useRef(new Map<string, ReadingPosition>());
  const directoryTitle = useRef<HTMLHeadingElement>(null);
  const draftAfterClose = useRef<string | null>(null);
  const previousDocument = useRef<string | null>(null);
  const [actionsContainer, setActionsContainer] =
    useState<HTMLDivElement | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<KnowledgeBaseFile | null>(
    null,
  );
  const [deleting, setDeleting] = useState(false);
  const drafts = useRef(new Map<string, DocumentDraft>());
  // DocumentPanel remounts when navigating the directory. A pending save
  // belongs to its draft until the server confirms the new document ID.
  const [savingIds, setSavingIds] = useState<Set<string>>(new Set());
  const creating =
    supportsDocuments && canManage && selection?.id.startsWith('draft:')
      ? selection.id
      : null;
  const activeDraft = useRef(creating);
  activeDraft.current = creating;
  const pending = Object.keys(draftNames);
  const draftIds = pending.filter((id) => id.startsWith('draft:')).reverse();
  if (creating && !draftIds.includes(creating)) draftIds.unshift(creating);
  const hasChanges = pending.length > 0;
  useUnsavedChanges(hasChanges);
  const leave = useBlocker(
    ({ currentLocation, nextLocation }) =>
      hasChanges &&
      (currentLocation.pathname !== nextLocation.pathname ||
        new URLSearchParams(nextLocation.search).get('id') !== kbId),
  );
  useEffect(() => {
    if (!hasChanges) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [hasChanges]);

  // Keep large Markdown bodies out of the directory's render cycle.
  function updateDraft(id: string, draft?: DocumentDraft) {
    const previous = drafts.current.get(id);
    if (draft) drafts.current.set(id, draft);
    else drafts.current.delete(id);
    if (previous?.name === draft?.name) return;
    setDraftNames((names) => {
      const next = { ...names };
      if (draft) next[id] = draft.name;
      else delete next[id];
      return next;
    });
  }

  // The file UUID also identifies uploads without a retained original.
  const openUploadedFile = useEffectEvent((rows: KnowledgeBaseFile[]) => {
    const pending = pendingUpload.current;
    pendingUpload.current = null;
    if (!pending || pending.previous !== selection) return;
    clearFilters();
    if (!pending.fileUuid) {
      onSelect(null); // ZIP imports and older servers have no single file ID.
      return;
    }
    const match = rows.find((row) => row.uuid === pending.fileUuid);
    if (match) onSelect(match.uuid);
  });

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function list() {
      try {
        const { files: rows } = await backendClient.getKnowledgeBaseFiles(
          kbId,
          {
            workspaceUuid,
            signal: controller.signal,
          },
        );
        if (controller.signal.aborted) return;
        setFailed(false);
        openUploadedFile(rows);
        setFiles(
          [...rows].sort((a, b) =>
            (b.created_at ?? '').localeCompare(a.created_at ?? ''),
          ),
        );
        if (rows.some((row) => ['pending', 'processing'].includes(row.status)))
          timer = setTimeout(list, 1500);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }
    void list();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
    // The project's hooks lint predates React's stable useEffectEvent.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kbId, workspaceUuid, refresh]);

  useEffect(() => {
    if (files) onFiles(files);
  }, [files, onFiles]);

  async function rename(id: string, fileName: string) {
    const { display_name } = await backendClient.renameKnowledgeBaseFile(
      kbId,
      id,
      fileName,
      { workspaceUuid },
    );
    setFiles(
      (rows) =>
        rows?.map((row) =>
          row.uuid === id ? { ...row, display_name } : row,
        ) ?? null,
    );
    setRefresh((n) => n + 1);
  }

  const selected =
    files?.find((file) => file.uuid === selection?.id) ?? files?.[0];
  const documentName = creating
    ? draftNames[creating]?.trim() || t('knowledge.editor.untitled')
    : selected?.display_name || selected?.file_name;

  const renameSelected =
    !creating && selected && canManage && !savingIds.has(selected.uuid)
      ? (name: string) => rename(selected.uuid, name)
      : undefined;

  function selectDocument(id: string) {
    const openingDraft = id.startsWith('draft:');
    if (openingDraft) clearFilters();
    if (openingDraft && !creating)
      previousDocument.current = selected?.uuid ?? null;
    // Wait until the drawer releases focus before mounting the draft title.
    draftAfterClose.current = directoryOpen && openingDraft ? id : null;
    setDirectoryOpen(false);
    if (!draftAfterClose.current) onSelect(id);
  }

  function upload() {
    setDirectoryOpen(false);
    setUploadOpen(true);
  }

  function setSaving(id: string, saving: boolean) {
    setSavingIds((current) => {
      const next = new Set(current);
      if (saving) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function saved(document: KnowledgeDocument, name: string, created: boolean) {
    setFiles((previous) => {
      if (created)
        return [
          {
            uuid: document.file_id,
            file_name: name,
            status: 'completed',
            document_version: document.version,
          },
          ...(previous ?? []).filter((row) => row.uuid !== document.file_id),
        ];
      return (
        previous?.map((row) =>
          row.uuid === document.file_id
            ? { ...row, document_version: document.version }
            : row,
        ) ?? null
      );
    });
    if (created) {
      if (creating) {
        const position = positions.current.get(creating);
        if (position) positions.current.set(document.file_id, position);
        positions.current.delete(creating);
      }
      if (creating === activeDraft.current) onSelect(document.file_id);
    }
    setRefresh((n) => n + 1);
  }

  const engineReady = !!ragEngine?.capabilities?.includes('doc_ingestion');
  function canDelete(file: KnowledgeBaseFile) {
    if (file.status === 'pending' || file.status === 'processing') return false;
    if (file.status === 'interrupted') return supportsDocuments;
    // Core can discard failed LangRAG imports without a running engine.
    return engineReady || (isLangRAG && file.status === 'failed');
  }

  async function remove() {
    if (!deleteTarget || !canDelete(deleteTarget) || deleting) return;
    setDeleting(true);
    try {
      await backendClient.deleteKnowledgeBaseFile(kbId, deleteTarget.uuid, {
        workspaceUuid,
      });
      if (issuesOnly && issues.length === 1) clearFilters();
      updateDraft(deleteTarget.uuid);
      positions.current.delete(deleteTarget.uuid);
      setDeleteTarget(null);
      setFiles(
        (prev) => prev?.filter((row) => row.uuid !== deleteTarget.uuid) ?? null,
      );
      setRefresh((n) => n + 1);
      toast.success(t('knowledge.documentsTab.fileDeleteSuccess'));
    } catch (error) {
      toast.error(
        t('knowledge.documentsTab.fileDeleteFailed') +
          (knowledgeErrorMessage(error) || t('common.error')),
      );
    } finally {
      setDeleting(false);
    }
  }

  const uploadLabel = t('knowledge.documentsTab.confirmUpload');
  const createLabel = t('knowledge.editor.create');
  const issues =
    files?.filter(
      (file) => file.status === 'failed' || file.status === 'interrupted',
    ) ?? [];
  const completed =
    files?.filter((file) => file.status === 'completed').length ?? 0;
  const needle = query.trim().toLocaleLowerCase();
  const visible = (issuesOnly ? issues : files || []).filter(
    (file) =>
      !needle ||
      [file.file_name, file.display_name].some((name) =>
        name?.toLocaleLowerCase().includes(needle),
      ),
  );
  const visibleDrafts = issuesOnly
    ? []
    : draftIds.filter((id) =>
        (draftNames[id]?.trim() || t('knowledge.editor.untitled'))
          .toLocaleLowerCase()
          .includes(needle),
      );
  const empty = files?.length === 0 && !draftIds.length && !failed && !creating;
  const directory = (
    <aside className="flex h-full min-h-0 min-w-0 flex-col bg-muted/60 @3xl/reader:rounded-s-(--lb-radius-card)">
      <div className="flex min-h-12 shrink-0 items-center gap-1 ps-4 pe-2">
        <h2 className="min-w-0 flex-1 truncate text-sm font-semibold">
          {t('knowledge.documents')}
          {files && (
            <span className="ms-1.5 font-normal text-muted-foreground tabular-nums">
              {files.length}
            </span>
          )}
        </h2>
        {canManage && (
          <div
            className="flex items-center gap-0.5"
            role="group"
            aria-label={t('knowledge.editor.add')}
          >
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  ref={uploadTrigger}
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="size-8 text-muted-foreground hover:text-foreground"
                  aria-label={uploadLabel}
                  disabled={!engineReady}
                  onClick={upload}
                >
                  <Upload />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">{uploadLabel}</TooltipContent>
            </Tooltip>
            {supportsDocuments && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    className="size-8 text-muted-foreground hover:text-foreground [&_svg]:size-[18px]"
                    aria-label={createLabel}
                    disabled={!engineReady}
                    onClick={() =>
                      selectDocument('draft:' + ++nextDraft.current)
                    }
                  >
                    <Plus />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">{createLabel}</TooltipContent>
              </Tooltip>
            )}
          </div>
        )}
      </div>
      {files && (
        <div className="max-h-[48%] shrink-0 space-y-3 overflow-y-auto px-3 pb-3">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 px-1 text-xs leading-5 wrap-anywhere text-muted-foreground">
            {mode && <span>{t('knowledgeTasks.' + mode)}</span>}
            <span data-testid="knowledge-progress" className="tabular-nums">
              {t('knowledgeTasks.indexed', {
                ready: completed,
                total: files.length,
              })}
            </span>
          </div>
          <div className="relative">
            <Search
              className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
              aria-hidden
            />
            <Input
              type="text"
              aria-label={t('knowledgeTasks.find')}
              placeholder={t('knowledgeTasks.find')}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              className="h-9 bg-background px-8 text-sm dark:bg-background"
            />
            {query && (
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label={t('common.clear')}
                className="absolute right-1 top-1 size-7"
                onClick={() => setQuery('')}
              >
                <X />
              </Button>
            )}
          </div>
          {(issues.length > 0 || issuesOnly) && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-pressed={issuesOnly}
              data-testid="knowledge-issues"
              className="h-auto min-h-8 w-full justify-start gap-1.5 whitespace-normal bg-amber-500/10 px-2 py-1 text-left text-xs text-amber-900 hover:bg-amber-500/15 aria-pressed:bg-amber-500/20 dark:text-amber-300"
              onClick={() => setIssuesOnly((current) => !current)}
            >
              <AlertCircle aria-hidden />
              {t('schedules.views.attention')}{' '}
              <span className="ms-auto tabular-nums">{issues.length}</span>
              {issuesOnly && <X aria-hidden />}
            </Button>
          )}
        </div>
      )}
      {files && (
        <nav
          aria-label={t('knowledge.documents')}
          className="flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto overscroll-contain px-2 pb-3"
        >
          {canManage &&
            supportsDocuments &&
            visibleDrafts.map((id) => (
              <button
                key={id}
                type="button"
                aria-current={id === creating ? 'true' : undefined}
                className="flex h-9 min-w-0 shrink-0 items-center gap-2.5 rounded-(--lb-radius-button) px-2.5 text-start text-sm text-foreground/80 hover:bg-accent aria-current:bg-(--lb-selection) aria-current:text-(--lb-link) pointer-coarse:h-10"
                onClick={() => selectDocument(id)}
              >
                <FilePlus2 className="size-4 shrink-0" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate">
                  {draftNames[id]?.trim() || t('knowledge.editor.untitled')}
                </span>
                <span className="shrink-0 text-xs text-muted-foreground">
                  {t(
                    savingIds.has(id)
                      ? 'common.saving'
                      : 'knowledge.editor.draft',
                  )}
                </span>
              </button>
            ))}
          {visible.length === 0 && visibleDrafts.length === 0 && (
            <div className="space-y-2 py-5 text-center text-sm text-muted-foreground">
              <p role="status">{t('knowledgeTasks.noMatch')}</p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={clearFilters}
              >
                {t('knowledgeTasks.reset')}
              </Button>
            </div>
          )}
          {visible.map((file) => (
            <DocumentRow
              key={file.uuid}
              file={file}
              hasDraft={file.uuid in draftNames}
              selected={!creating && selected?.uuid === file.uuid}
              canManage={canManage && !savingIds.has(file.uuid)}
              canDelete={canDelete(file)}
              onSelect={selectDocument}
              onRename={rename}
              onDelete={setDeleteTarget}
            />
          ))}
        </nav>
      )}
    </aside>
  );

  return (
    <div
      data-knowledge-reader
      className="@container/reader flex h-full min-h-0"
    >
      {empty ? (
        <section
          className="mx-auto w-full max-w-lg overflow-y-auto px-4 pt-12 pb-6 text-center @lg/reader:pt-24"
          data-empty-library=""
        >
          <img
            className="mx-auto mb-4"
            src="/brand/knowledge.svg"
            width="64"
            height="64"
            alt=""
          />
          <h1 className="text-2xl font-semibold tracking-tight">
            {t('knowledge.documentsTab.noResults')}
          </h1>
          {canManage && engineReady && (
            <p className="mx-auto mt-2 max-w-sm text-sm leading-relaxed text-muted-foreground">
              {t('knowledgeTasks.firstImport')}
            </p>
          )}
          {canManage && (
            <div className="mt-6 flex flex-wrap items-center justify-center gap-2">
              <Button
                type="button"
                disabled={!engineReady}
                onClick={upload}
                ref={uploadTrigger}
              >
                <Upload aria-hidden />
                {uploadLabel}
              </Button>
              {supportsDocuments && (
                <Button
                  type="button"
                  variant="outline"
                  disabled={!engineReady}
                  onClick={() => selectDocument('draft:' + ++nextDraft.current)}
                >
                  <FilePlus2 aria-hidden />
                  {createLabel}
                </Button>
              )}
            </div>
          )}
        </section>
      ) : (
        <>
          <DocumentDirectoryPane>{directory}</DocumentDirectoryPane>
          <section className="@container/panel flex min-h-0 min-w-0 flex-1 flex-col">
            <header className="flex min-h-12 shrink-0 flex-wrap items-center gap-1 border-b border-border/70 py-1.5 px-2 @3xl/reader:ps-5 @3xl/reader:pe-3">
              <Sheet open={directoryOpen} onOpenChange={setDirectoryOpen}>
                <SheetTrigger asChild>
                  <Button
                    ref={directoryTrigger}
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label={t('knowledge.documents')}
                    className="size-8 text-muted-foreground @3xl/reader:hidden"
                  >
                    <Files aria-hidden="true" />
                  </Button>
                </SheetTrigger>
                <SheetContent
                  side="left"
                  aria-describedby={undefined}
                  className="w-72 gap-0 p-0 [&_aside>div:first-child]:ps-4 [&_aside>div:first-child]:pe-11"
                  onOpenAutoFocus={(event) => {
                    event.preventDefault();
                    directoryTitle.current?.focus();
                  }}
                  onCloseAutoFocus={(event) => {
                    if (draftAfterClose.current) {
                      event.preventDefault();
                      onSelect(draftAfterClose.current);
                      draftAfterClose.current = null;
                    } else if (uploadOpen) event.preventDefault();
                  }}
                >
                  <SheetTitle
                    ref={directoryTitle}
                    tabIndex={-1}
                    className="sr-only"
                  >
                    {t('knowledge.documents')}
                  </SheetTitle>
                  {directory}
                </SheetContent>
              </Sheet>
              <div className="min-w-24 flex-1 truncate px-1 text-sm font-medium">
                {creating ? (
                  <label htmlFor="kb-document-title" className="cursor-text">
                    {documentName}
                  </label>
                ) : (
                  documentName && (
                    <DocumentTitle
                      key={selected?.uuid}
                      compact
                      name={documentName}
                      onRename={renameSelected}
                    />
                  )
                )}
              </div>
              <div
                ref={setActionsContainer}
                className="ms-auto flex max-w-full flex-wrap items-center justify-end gap-1 empty:hidden"
                role="group"
                aria-label={t('knowledge.editor.actions')}
              />
            </header>
            <div className="min-h-0 flex-1 overflow-hidden">
              {failed ? (
                <EntityLoadState
                  error
                  onRetry={() => setRefresh((n) => n + 1)}
                />
              ) : !files ? (
                <EntityLoadState />
              ) : creating || selected ? (
                <DocumentPanel
                  key={
                    creating ??
                    [
                      selected!.uuid,
                      selected!.document_version,
                      selection?.jump,
                    ].join(':')
                  }
                  id={creating ?? selected!.uuid}
                  saving={savingIds.has(creating ?? selected!.uuid)}
                  setSaving={setSaving}
                  onDelete={setDeleteTarget}
                  positions={positions.current}
                  updateDraft={updateDraft}
                  actionsContainer={actionsContainer}
                  file={creating ? undefined : selected}
                  passage={
                    !creating && selection?.id === selected?.uuid
                      ? selection?.passage
                      : undefined
                  }
                  files={files}
                  kbId={kbId}
                  workspaceUuid={workspaceUuid}
                  page={
                    !creating && selection?.id === selected?.uuid
                      ? selection?.page
                      : undefined
                  }
                  canManage={canManage}
                  engineReady={engineReady}
                  supportsDocuments={supportsDocuments}
                  drafts={drafts.current}
                  onSaved={saved}
                  onRename={renameSelected}
                  onCancelNew={() => {
                    if (creating) positions.current.delete(creating);
                    onSelect(previousDocument.current);
                  }}
                  onSelect={onSelect}
                  onRetrieve={onRetrieve}
                />
              ) : null}
            </div>
          </section>
        </>
      )}
      {canManage && engineReady && (
        <Dialog
          open={uploadOpen}
          onOpenChange={(open) => {
            if (!submittingFiles) setUploadOpen(open);
          }}
        >
          <DialogContent
            hideCloseButton={submittingFiles}
            className="max-h-[90dvh] grid-cols-[minmax(0,1fr)] overflow-y-auto sm:max-w-md sm:has-[[data-batch]]:max-w-xl"
            aria-describedby={undefined}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              const target = uploadTrigger.current?.getClientRects().length
                ? uploadTrigger.current
                : directoryTrigger.current;
              target?.focus();
            }}
          >
            <DialogHeader>
              <DialogTitle>
                {t('knowledge.documentsTab.confirmUpload')}
              </DialogTitle>
            </DialogHeader>
            <FileUploadZone
              kbId={kbId}
              workspaceUuid={workspaceUuid}
              isLangRAG={isLangRAG}
              ragEngine={ragEngine}
              onSubmitting={setSubmittingFiles}
              onUploadSuccess={(fileUuid, complete) => {
                if (complete) {
                  pendingUpload.current = { fileUuid, previous: selection };
                  setUploadOpen(false);
                }
                setRefresh((n) => n + 1);
              }}
            />
          </DialogContent>
        </Dialog>
      )}
      {leave.state === 'blocked' && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) leave.reset();
          }}
        >
          <DialogContent>
            <DialogHeader>
              <DialogTitle>{t('knowledge.editor.discard')}</DialogTitle>
              <DialogDescription>
                {t('knowledge.editor.leaveWarning')}
              </DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button variant="outline" onClick={leave.reset}>
                {t('common.cancel')}
              </Button>
              <Button variant="destructive" onClick={leave.proceed}>
                {t('knowledge.editor.discard')}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
      <Dialog
        open={!!deleteTarget}
        onOpenChange={(open) => {
          if (!open && !deleting) setDeleteTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('common.confirmDelete')}</DialogTitle>
            <DialogDescription className="break-all">
              {deleteTarget?.display_name ?? deleteTarget?.file_name}
              {deleteTarget?.status === 'interrupted' && (
                <span className="mt-2 block break-normal">
                  {t('knowledge.documentsTab.confirmCleanup')}
                </span>
              )}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setDeleteTarget(null)}
              disabled={deleting}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={deleting}
              onClick={remove}
            >
              {t('common.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
