import { useEffect, useState } from 'react';
import { Plus } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { httpClient } from '@/app/infra/http/HttpClient';
import type { KnowledgeBaseFile } from '@/app/infra/entities/api';
import type { I18nObject, CustomApiError } from '@/app/infra/entities/common';
import EntityLoadState from '@/components/EntityLoadState';
import { Button } from '@/components/ui/button';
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
import DocumentReader from './DocumentReader';
import DocumentRow from './DocumentRow';

export default function KBDoc({
  kbId,
  workspaceUuid,
  canManage,
  ragEngineName,
  ragEngineCapabilities,
  selection,
  onSelect,
  onFiles,
  onRetrieve,
}: {
  kbId: string;
  workspaceUuid: string;
  canManage: boolean;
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
  const [deleteTarget, setDeleteTarget] = useState<KnowledgeBaseFile | null>(
    null,
  );
  const [deleting, setDeleting] = useState(false);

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

  async function remove() {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    try {
      await httpClient.deleteKnowledgeBaseFile(kbId, deleteTarget.uuid, {
        workspaceUuid,
      });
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

  return (
    <div className="grid h-full min-h-0 grid-cols-1 grid-rows-[auto_1fr] border-t md:grid-cols-[minmax(12rem,16rem)_minmax(0,1fr)] md:grid-rows-1">
      <aside className="flex min-h-0 min-w-0 flex-col border-b md:border-b-0 md:border-e">
        <div className="flex min-h-12 items-center justify-between gap-2 px-2">
          <h2 className="px-2 text-sm font-semibold">
            {t('knowledge.documents')}
          </h2>
          {canManage && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="size-8"
                  aria-label={t('knowledge.documentsTab.confirmUpload')}
                  onClick={() => setUploadOpen(true)}
                >
                  <Plus className="size-4" aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom" sideOffset={4}>
                {t('knowledge.documentsTab.confirmUpload')}
              </TooltipContent>
            </Tooltip>
          )}
        </div>
        {files && (
          <nav
            aria-label={t('knowledge.documents')}
            className="flex max-h-40 flex-col gap-1 overflow-y-auto px-2 pb-2 md:max-h-none"
          >
            {files.map((file) => (
              <DocumentRow
                key={file.uuid}
                file={file}
                selected={selected?.uuid === file.uuid}
                canManage={canManage}
                onSelect={onSelect}
                onRename={rename}
                onDelete={setDeleteTarget}
              />
            ))}
          </nav>
        )}
      </aside>
      <section className="min-h-0 min-w-0 overflow-y-auto">
        {failed ? (
          <EntityLoadState error onRetry={() => setRefresh((n) => n + 1)} />
        ) : !files ? (
          <EntityLoadState />
        ) : selected ? (
          <div className="flex h-full min-h-0 flex-col">
            <div className="flex min-w-0 items-center gap-2 border-b px-4 py-2 text-sm">
              <span
                className="min-w-0 flex-1 truncate font-medium"
                title={selected.display_name ?? selected.file_name}
              >
                {selected.display_name ?? selected.file_name}
              </span>
              {selected.status !== 'completed' && (
                <span className="text-xs text-muted-foreground">
                  {t(`knowledge.documentsTab.${selected.status}`, {
                    defaultValue: selected.status,
                  })}
                </span>
              )}
            </div>
            <DocumentReader
              key={selected.uuid + ':' + (selected.artifact_id ?? 'legacy')}
              file={selected}
              page={
                selected.uuid === selection?.id ? selection?.page : undefined
              }
              files={files}
              kbId={kbId}
              workspaceUuid={workspaceUuid}
              onSelect={onSelect}
              onRetrieve={onRetrieve}
            />
          </div>
        ) : (
          <div className="flex min-h-56 items-center justify-center p-6">
            <p className="text-sm text-muted-foreground">
              {t('knowledge.documentsTab.noResults')}
            </p>
          </div>
        )}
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
