import { type ReactNode, useEffect, useRef, useState } from 'react';
import {
  CircleHelp,
  FilePlus2,
  Files,
  FolderOpen,
  Plus,
  Upload,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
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

export default function KBDoc({
  kbId,
  kbName,
  libraryActions,
  workspaceUuid,
  canManage,
  supportsDocuments,
  ragEngineName,
  ragEngineCapabilities,
  selection,
  onSelect,
  onFiles,
  onRetrieve,
}: {
  kbId: string;
  kbName: string;
  libraryActions: ReactNode;
  workspaceUuid: string;
  canManage: boolean;
  supportsDocuments: boolean;
  ragEngineName?: I18nObject;
  ragEngineCapabilities?: string[];
  selection: { id: string; page?: number } | null;
  onSelect: (id: string | null) => void;
  onFiles: (files: KnowledgeBaseFile[]) => void;
  onRetrieve: () => void;
}) {
  const { t } = useTranslation();
  const [files, setFiles] = useState<KnowledgeBaseFile[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [directoryOpen, setDirectoryOpen] = useState(false);
  const [draftName, setDraftName] = useState('');
  const directoryTitle = useRef<HTMLHeadingElement>(null);
  const createAfterClose = useRef(false);
  const previousDocument = useRef<string | null>(null);
  const [actionsContainer, setActionsContainer] =
    useState<HTMLDivElement | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<KnowledgeBaseFile | null>(
    null,
  );
  const [deleting, setDeleting] = useState(false);
  const drafts = useRef(new Map<string, DocumentDraft>());
  const creating =
    supportsDocuments && canManage && selection?.id === 'new-document';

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
        setFiles(
          [...rows].sort((a, b) =>
            (b.created_at ?? '').localeCompare(a.created_at ?? ''),
          ),
        );
        if (rows.some((row) => ['pending', 'processing'].includes(row.status)))
          timer = setTimeout(list, 5000);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }
    void list();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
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
    ? draftName.trim() || t('knowledge.editor.untitled')
    : selected?.display_name || selected?.file_name;

  function selectDocument(id: string) {
    if (id === 'new-document' && !creating) {
      previousDocument.current = selected?.uuid ?? null;
      setDraftName(drafts.current.get('')?.name ?? '');
    }
    // Wait until the mobile drawer releases its focus trap before mounting the title input.
    createAfterClose.current = directoryOpen && id === 'new-document';
    setDirectoryOpen(false);
    if (!createAfterClose.current) onSelect(id);
  }

  function upload() {
    setDirectoryOpen(false);
    setUploadOpen(true);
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
      setDraftName('');
      onSelect(document.file_id);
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
      drafts.current.delete(deleteTarget.uuid);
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
                  if (creating) event.preventDefault();
                }}
              >
                <DropdownMenuItem
                  onSelect={() => selectDocument('new-document')}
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
          {files.map((file) => (
            <DocumentRow
              key={file.uuid}
              file={file}
              selected={!creating && selected?.uuid === file.uuid}
              canManage={canManage}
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
                if (createAfterClose.current) {
                  event.preventDefault();
                  createAfterClose.current = false;
                  onSelect('new-document');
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
                <BreadcrumbPage
                  title={documentName || kbName}
                  className="truncate"
                >
                  {documentName || kbName}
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
              key={creating ? 'new-document' : selected!.uuid}
              actionsContainer={actionsContainer}
              onDraftNameChange={setDraftName}
              file={creating ? undefined : selected}
              files={files}
              kbId={kbId}
              workspaceUuid={workspaceUuid}
              page={
                selection?.id === selected?.uuid ? selection?.page : undefined
              }
              canManage={canManage}
              supportsDocuments={supportsDocuments}
              drafts={drafts.current}
              onSaved={saved}
              onCancelNew={() => {
                setDraftName('');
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
          <DialogContent>
            <DialogHeader>
              <DialogTitle>
                {t('knowledge.documentsTab.confirmUpload')}
              </DialogTitle>
              <DialogDescription>
                {t('knowledge.documentsTab.supportedFormats')}
              </DialogDescription>
            </DialogHeader>
            <FileUploadZone
              kbId={kbId}
              workspaceUuid={workspaceUuid}
              ragEngineName={ragEngineName}
              ragEngineCapabilities={ragEngineCapabilities}
              onUploadSuccess={() => {
                setUploadOpen(false);
                onSelect(null);
                setRefresh((n) => n + 1);
              }}
            />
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
