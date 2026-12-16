import { useEffect, useEffectEvent, useRef, useState } from 'react';
import {
  type LucideIcon,
  CircleHelp,
  Search,
  Settings2,
  FilePlus2,
  Files,
  FolderOpen,
  Plus,
  Upload,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link, useBlocker } from 'react-router-dom';
import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import type { ReadingPosition } from './DocumentCanvas';
import { toast } from 'sonner';
import { httpClient } from '@/app/infra/http/HttpClient';
import type {
  KnowledgeBaseFile,
  KnowledgeDocument,
} from '@/app/infra/entities/api';
import type { I18nObject, CustomApiError } from '@/app/infra/entities/common';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from '@/components/ui/breadcrumb';
import {
  Sheet,
  SheetContent,
  SheetTitle,
  SheetTrigger,
} from '@/components/ui/sheet';
import { SidebarTrigger } from '@/components/ui/sidebar';
import { sidebarConfigList } from '@/app/home/components/home-sidebar/sidbarConfigList';
import { extractI18nObject } from '@/i18n/I18nProvider';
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
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import DocumentRow from './DocumentRow';

const helpLink = sidebarConfigList.find(
  (item) => item.id === 'knowledge',
)?.helpLink;

export function KnowledgeHeaderAction({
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

export default function KBDoc({
  kbId,
  kbName,
  onSettings,
  workspaceUuid,
  canManage,
  supportsDocuments,
  isLangRAG,
  ragEngineName,
  ragEngineCapabilities,
  selection,
  onSelect,
  onFiles,
  onRetrieve,
}: {
  kbId: string;
  kbName: string;
  onSettings: () => void;
  workspaceUuid: string;
  canManage: boolean;
  supportsDocuments: boolean;
  isLangRAG: boolean;
  ragEngineName?: I18nObject;
  ragEngineCapabilities?: string[];
  selection: {
    id: string;
    page?: number;
    passage?: string;
    jump?: number;
  } | null;
  onSelect: (id: string | null) => void;
  onFiles: (files: KnowledgeBaseFile[]) => void;
  onRetrieve: () => void;
}) {
  const { t } = useTranslation();
  const [files, setFiles] = useState<KnowledgeBaseFile[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [uploadOpen, setUploadOpen] = useState(false);
  const addTrigger = useRef<HTMLButtonElement>(null);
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
  const afterDirectoryClose = useRef<(() => void) | null>(null);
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
        const { files: rows } = await httpClient.getKnowledgeBaseFiles(kbId, {
          workspaceUuid,
          signal: controller.signal,
        });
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
    const { display_name } = await httpClient.renameKnowledgeBaseFile(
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
    : selected?.display_name || selected?.file_name || t('knowledge.documents');

  function selectDocument(id: string) {
    const openingDraft = id.startsWith('draft:');
    if (openingDraft && !creating)
      previousDocument.current = selected?.uuid ?? null;
    if (openingDraft && directoryOpen) {
      closeDirectoryThen(() => onSelect(id));
      return;
    }
    setDirectoryOpen(false);
    onSelect(id);
  }

  // Let the drawer release focus before opening a dialog or focusing a draft title.
  function closeDirectoryThen(action: () => void) {
    afterDirectoryClose.current = action;
    setDirectoryOpen(false);
  }

  function openLibraryAction(action: () => void) {
    if (!directoryOpen) return action();
    closeDirectoryThen(() => {
      directoryTrigger.current?.focus({ preventScroll: true });
      action();
    });
  }

  const libraryActions = (
    <>
      <KnowledgeHeaderAction
        label={t('knowledge.retrieve')}
        icon={Search}
        onClick={() => openLibraryAction(onRetrieve)}
      />
      <KnowledgeHeaderAction
        label={t('knowledge.librarySettings')}
        icon={Settings2}
        onClick={() => openLibraryAction(onSettings)}
      />
    </>
  );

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

  async function remove() {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    try {
      await httpClient.deleteKnowledgeBaseFile(kbId, deleteTarget.uuid, {
        workspaceUuid,
      });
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
          (error as CustomApiError).msg,
      );
    } finally {
      setDeleting(false);
    }
  }

  const addLabel = t(
    supportsDocuments
      ? 'knowledge.editor.add'
      : 'knowledge.documentsTab.confirmUpload',
  );
  const addButton = (
    <Button
      ref={addTrigger}
      type="button"
      size="icon"
      variant="ghost"
      className="size-7 text-muted-foreground hover:text-foreground [&_svg]:size-[18px]"
      aria-label={addLabel}
      onClick={supportsDocuments ? undefined : upload}
    >
      <Plus className="size-4" aria-hidden="true" />
    </Button>
  );
  const directory = (
    <aside className="flex h-full min-h-0 min-w-0 flex-col bg-muted/20">
      <div className="flex h-12 shrink-0 items-center gap-1 px-2">
        <SidebarTrigger className="hidden text-muted-foreground @3xl/reader:inline-flex" />
        <h2
          title={kbName}
          className="min-w-0 flex-1 truncate text-sm font-semibold"
        >
          {kbName}
        </h2>
        {canManage && (
          <DropdownMenu>
            <Tooltip>
              <TooltipTrigger asChild>
                {supportsDocuments ? (
                  <DropdownMenuTrigger asChild>{addButton}</DropdownMenuTrigger>
                ) : (
                  addButton
                )}
              </TooltipTrigger>
              <TooltipContent side="bottom" sideOffset={4}>
                {addLabel}
              </TooltipContent>
            </Tooltip>
            {supportsDocuments && (
              <DropdownMenuContent
                align="end"
                onCloseAutoFocus={(event) => {
                  if (creating || uploadOpen) event.preventDefault();
                }}
              >
                <DropdownMenuItem
                  onSelect={() =>
                    selectDocument('draft:' + ++nextDraft.current)
                  }
                >
                  <FilePlus2 />
                  {t('knowledge.editor.create')}
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={upload}>
                  <Upload />
                  {t('knowledge.documentsTab.confirmUpload')}
                </DropdownMenuItem>
              </DropdownMenuContent>
            )}
          </DropdownMenu>
        )}
      </div>
      {files && (
        <nav
          aria-label={t('knowledge.documents')}
          className="flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto overscroll-contain px-2 pb-3"
        >
          {canManage &&
            supportsDocuments &&
            draftIds.map((id) => (
              <button
                key={id}
                type="button"
                aria-current={id === creating ? 'true' : undefined}
                className="flex h-9 min-w-0 shrink-0 items-center gap-2.5 rounded-md px-2.5 text-start text-sm text-foreground/80 hover:bg-foreground/[0.04] aria-current:bg-foreground/[0.065] aria-current:text-foreground pointer-coarse:h-10 dark:aria-current:bg-foreground/10"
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
          {files.map((file) => (
            <DocumentRow
              key={file.uuid}
              file={file}
              hasDraft={file.uuid in draftNames}
              selected={!creating && selected?.uuid === file.uuid}
              canManage={canManage && !savingIds.has(file.uuid)}
              canDelete={file.status !== 'interrupted' || supportsDocuments}
              onSelect={selectDocument}
              onRename={rename}
              onDelete={setDeleteTarget}
            />
          ))}
        </nav>
      )}
    </aside>
  );

  const help = helpLink && (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          asChild
          variant="ghost"
          size="icon"
          className="size-8 text-muted-foreground/80"
        >
          <a
            href={extractI18nObject(helpLink)}
            aria-label={t('common.helpDocs')}
            target="_blank"
            rel="noopener noreferrer"
          >
            <CircleHelp aria-hidden="true" />
          </a>
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{t('common.helpDocs')}</TooltipContent>
    </Tooltip>
  );
  return (
    <div
      data-knowledge-reader
      className="@container/reader flex h-full min-h-0"
    >
      <div className="hidden w-60 shrink-0 border-e border-border/75 @3xl/reader:block">
        {directory}
      </div>
      <section className="flex min-h-0 min-w-0 flex-1 flex-col">
        <header className="flex h-12 shrink-0 items-center gap-1 border-b border-border/75 px-2 @3xl/reader:ps-5 @3xl/reader:pe-3">
          <SidebarTrigger className="text-muted-foreground @3xl/reader:hidden" />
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
                const action = afterDirectoryClose.current;
                afterDirectoryClose.current = null;
                if (action || uploadOpen) event.preventDefault();
                action?.();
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
              <div className="flex shrink-0 items-center gap-1 border-t p-2">
                {help}
                {libraryActions}
              </div>
            </SheetContent>
          </Sheet>
          <Breadcrumb className="min-w-0 flex-1">
            <BreadcrumbList className="flex-nowrap gap-2">
              <BreadcrumbItem className="hidden shrink-0 @xl/reader:flex">
                <BreadcrumbLink asChild>
                  <Link to="/home/knowledge">{t('knowledge.title')}</Link>
                </BreadcrumbLink>
              </BreadcrumbItem>
              <BreadcrumbSeparator className="hidden text-muted-foreground/70 @xl/reader:block" />
              <BreadcrumbItem className="min-w-0">
                <BreadcrumbPage title={documentName} className="truncate">
                  {documentName}
                </BreadcrumbPage>
              </BreadcrumbItem>
            </BreadcrumbList>
          </Breadcrumb>
          <div className="hidden @xl/reader:flex">{help}</div>
          <div className="hidden items-center gap-1 @sm/reader:flex">
            {libraryActions}
          </div>
          <div
            ref={setActionsContainer}
            className="flex shrink-0 items-center gap-1 empty:hidden"
          />
        </header>
        <div className="min-h-0 flex-1 overflow-hidden">
          {failed ? (
            <EntityLoadState error onRetry={() => setRefresh((n) => n + 1)} />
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
              supportsDocuments={supportsDocuments}
              drafts={drafts.current}
              onSaved={saved}
              onCancelNew={() => {
                if (creating) positions.current.delete(creating);
                onSelect(previousDocument.current);
              }}
              onSelect={onSelect}
              onRetrieve={onRetrieve}
            />
          ) : (
            <div className="flex h-full flex-col items-center justify-center gap-2 px-6 pb-12 text-center">
              <FolderOpen
                className="mb-2 size-9 text-muted-foreground/60"
                strokeWidth={1.4}
                aria-hidden="true"
              />
              <p className="text-base font-medium">
                {t('knowledge.documentsTab.noResults')}
              </p>
              {canManage && supportsDocuments && (
                <p className="hidden text-sm text-muted-foreground @3xl/reader:block">
                  {t('knowledge.editor.emptyHint')}
                </p>
              )}
              {canManage && (
                <Button
                  variant="outline"
                  size="sm"
                  className="@3xl/reader:hidden"
                  onClick={() => setDirectoryOpen(true)}
                >
                  <Files aria-hidden="true" />
                  {t('knowledge.documents')}
                </Button>
              )}
            </div>
          )}
        </div>
      </section>
      {canManage && (
        <Dialog open={uploadOpen} onOpenChange={setUploadOpen}>
          <DialogContent
            className="grid-cols-1"
            aria-describedby={undefined}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              const target = addTrigger.current?.getClientRects().length
                ? addTrigger.current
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
              ragEngineName={ragEngineName}
              ragEngineCapabilities={ragEngineCapabilities}
              onUploadSuccess={(fileUuid, active) => {
                if (active) {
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
