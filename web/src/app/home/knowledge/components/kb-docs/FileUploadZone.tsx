import { useEffect, useRef, useState } from 'react';
import {
  CheckCircle2,
  CircleAlert,
  CloudUpload,
  FilePlus2,
  FileText,
  LoaderCircle,
  X,
} from 'lucide-react';
import CopyableId from '@/components/CopyableId';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import type { KnowledgeEngineInfo } from '@/app/infra/entities/api';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { httpClient } from '@/app/infra/http/HttpClient';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import type { CustomApiError } from '@/app/infra/entities/common';
import { cn } from '@/lib/utils';
import { langRAGCanParse, uploadFormats } from './upload-formats';

interface FileUploadZoneProps {
  kbId: string;
  workspaceUuid: string;
  isLangRAG: boolean;
  supportsDocuments: boolean;
  ragEngine?: KnowledgeEngineInfo;
  onSubmitting: (busy: boolean) => void;
  onUploadSuccess: (fileUuid: string | undefined, complete: boolean) => void;
}

interface UploadError {
  title: string;
  message: string;
  code?: string | number;
  requestId?: string;
}

interface Upload {
  id: number;
  status:
    | 'checking'
    | 'invalid'
    | 'checkFailed'
    | 'ready'
    | 'uploading'
    | 'failed'
    | 'done';
  error?: UploadError;
  file: File;
}

function UploadAlert({ error }: { error: UploadError }) {
  const { t } = useTranslation();
  return (
    <Alert className="border-destructive/25 bg-destructive/5 [overflow-wrap:anywhere] [&>svg]:text-destructive">
      <CircleAlert className="text-destructive" aria-hidden="true" />
      <AlertTitle className="line-clamp-none font-semibold">
        {error.title}
      </AlertTitle>
      <AlertDescription className="min-w-0 gap-1">
        <p className="max-h-32 overflow-y-auto whitespace-pre-wrap text-foreground/80">
          {error.message}
        </p>
        {error.code === 'internal_error' && error.requestId && (
          <p>{t('knowledge.documentsTab.reportError')}</p>
        )}
        {(error.code != null || error.requestId) && (
          <dl className="mt-2 grid w-full grid-cols-[auto_minmax(0,1fr)] items-baseline gap-x-3 gap-y-1 border-t border-destructive/15 pt-2 text-xs">
            {error.code != null && (
              <>
                <dt>{t('knowledge.documentsTab.errorCode')}</dt>
                <dd className="select-all font-mono text-foreground/80">
                  {error.code}
                </dd>
              </>
            )}
            {error.requestId && (
              <>
                <dt>{t('knowledge.documentsTab.requestId')}</dt>
                <dd>
                  <CopyableId
                    className="flex [&>code]:bg-transparent [&>code]:px-0"
                    value={error.requestId}
                    label={t('knowledge.documentsTab.requestId')}
                  />
                </dd>
              </>
            )}
          </dl>
        )}
      </AlertDescription>
    </Alert>
  );
}

export default function FileUploadZone({
  kbId,
  workspaceUuid,
  isLangRAG,
  supportsDocuments,
  ragEngine,
  onUploadSuccess,
  onSubmitting,
}: FileUploadZoneProps) {
  const { t, i18n } = useTranslation();
  const [isDragOver, setIsDragOver] = useState(false);
  const [items, setItems] = useState<Upload[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [convertToMarkdown, setConvertToMarkdown] = useState(true);
  const nextId = useRef(0);
  const canParse = ragEngine?.capabilities?.includes('doc_parsing');
  const active = useRef(true);

  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);

  function update(id: number, change: Partial<Upload>) {
    setItems((rows) =>
      rows.map((row) => (row.id === id ? { ...row, ...change } : row)),
    );
  }

  function failure(title: string, cause: unknown): UploadError {
    const {
      code,
      msg,
      request_id: requestId,
    } = (cause ?? {}) as CustomApiError;
    const message =
      code === 'knowledge_image_too_large'
        ? t('knowledge.documentsTab.imageLimit')
        : code === -1 && msg === 'Network Error'
          ? t('knowledge.documentsTab.networkError')
          : msg || t('knowledge.documentsTab.uploadError');
    return { title, message, code: code === -1 ? undefined : code, requestId };
  }

  // Check files in order to avoid loading a whole batch into memory at once.
  async function prepare(rows: Upload[]) {
    for (const { id, file } of rows) {
      if (!active.current) return;
      const title = t('knowledge.documentsTab.checkFailed');
      try {
        const message = !file.size
          ? t('knowledge.documentsTab.emptyFile')
          : file.size > 10 * 1024 * 1024
            ? t('knowledge.documentsTab.fileSizeExceeded')
            : /\.pdf$/i.test(file.name) &&
                (await file.slice(0, 5).text()) !== '%PDF-'
              ? t('knowledge.documentsTab.invalidPdf')
              : isLangRAG && /\.doc$/i.test(file.name)
                ? t('knowledge.documentsTab.convertDoc')
                : !canParse || (isLangRAG && !(await langRAGCanParse(file)))
                  ? t('knowledge.documentsTab.unsupportedFormat')
                  : '';
        if (message) {
          update(id, { status: 'invalid', error: { title, message } });
          continue;
        }
        update(id, {
          status: 'ready',
          error: undefined,
        });
      } catch (cause) {
        update(id, { status: 'checkFailed', error: failure(title, cause) });
      }
    }
  }

  const checking = items.some((item) => item.status === 'checking');
  const busy = submitting || checking;
  const batch = items.length > 1;
  const ready = items.filter((item) => item.status === 'ready');
  const submitted = items.filter((item) => item.status === 'done').length;

  function supportsConversion(file: File) {
    return supportsDocuments && /\.(pdf|docx|zip)$/i.test(file.name);
  }

  const showConversion = items.some(
    ({ file, status }) =>
      status !== 'invalid' && status !== 'done' && supportsConversion(file),
  );

  function select(files: FileList | null) {
    if (!files?.length || busy) return;
    if (!showConversion) setConvertToMarkdown(true);
    const rows = Array.from(files, (file): Upload => ({
      id: nextId.current++,
      file,
      status: 'checking',
    }));
    setItems((current) =>
      current.length === 1 && current[0].status === 'invalid'
        ? rows
        : [...current, ...rows],
    );
    void prepare(rows);
  }

  // Failed rows stay retryable; successful submissions are excluded from subsequent retries.
  async function submit(rows: Upload[]) {
    if (busy || !rows.length) return;
    setSubmitting(true);
    onSubmitting(true);
    let count = 0;
    let lastUuid: string | undefined;
    try {
      for (const { id, file } of rows) {
        if (!active.current) break;
        update(id, { status: 'uploading', error: undefined });
        let title = t('knowledge.documentsTab.transferFailed');
        try {
          const { file_id } = await httpClient.uploadDocumentFile(file, {
            workspaceUuid,
          });
          title = t('knowledge.documentsTab.importFailed');
          const result = await httpClient.addKnowledgeBaseFile(
            kbId,
            file_id,
            workspaceUuid,
            supportsConversion(file) ? convertToMarkdown : undefined,
          );
          lastUuid = result.file_uuid;
          count++;
          update(id, { status: 'done' });
        } catch (cause) {
          const error = failure(title, cause);
          update(id, { status: 'failed', error });
          if (!active.current)
            toast.error(title, {
              description: [
                file.name,
                error.message,
                error.code,
                error.requestId,
              ]
                .filter(Boolean)
                .join(' · '),
            });
        }
      }
    } finally {
      setSubmitting(false);
      onSubmitting(false);
    }
    if (count) {
      toast.success(
        batch
          ? t('knowledge.documentsTab.batchSubmitted', { count })
          : t('knowledge.documentsTab.uploadSuccess', {
              name: rows[0].file.name,
            }),
      );
      onUploadSuccess(
        lastUuid,
        active.current && submitted + count === items.length,
      );
    }
  }

  const formats = uploadFormats();
  const separator = /^(zh|ja)/.test(i18n.language) ? '、' : ', ';
  return (
    <div
      className="@container min-w-0 space-y-4"
      data-batch={batch || undefined}
    >
      <label
        className={cn(
          'relative flex items-center justify-center rounded-lg border border-dashed text-center transition-colors has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring',
          items.length ? 'gap-2 p-2.5' : 'min-h-32 flex-col gap-1.5 px-4 py-5',
          isDragOver
            ? 'border-primary bg-primary/5'
            : 'border-muted-foreground/40 bg-muted/20 hover:bg-muted/50',
          busy && 'opacity-60',
        )}
        onDragOver={(event) => {
          event.preventDefault();
          if (!busy) setIsDragOver(true);
        }}
        onDragLeave={() => setIsDragOver(false)}
        onDrop={(event) => {
          event.preventDefault();
          setIsDragOver(false);
          select(event.dataTransfer.files);
        }}
      >
        {items.length ? (
          <FilePlus2 className="size-4 text-muted-foreground" />
        ) : (
          <CloudUpload className="mb-1 size-6 text-muted-foreground" />
        )}
        <span className="text-sm font-medium">
          {t(
            items.length
              ? 'knowledge.documentsTab.addFiles'
              : 'knowledge.documentsTab.dragAndDrop',
          )}
        </span>
        {!items.length && (
          <span className="text-xs text-muted-foreground">
            {t('knowledge.documentsTab.supportedFormats', {
              formats: formats.join(separator),
            })}
          </span>
        )}
        <input
          type="file"
          multiple
          id="file-upload"
          disabled={busy}
          className="absolute inset-0 size-full cursor-pointer opacity-0"
          onChange={(event) => {
            select(event.target.files);
            event.target.value = '';
          }}
        />
      </label>
      {!!items.length && (
        <>
          <ul className="max-h-[min(50dvh,26rem)] divide-y overflow-y-auto overscroll-contain rounded-lg border">
            {items.map((item) => {
              const { id, file, status, error } = item;
              const retry = status === 'failed' || status === 'checkFailed';
              return (
                <li
                  key={id}
                  aria-label={file.name}
                  className="space-y-2 px-3 py-2"
                >
                  <div className="flex min-w-0 items-center gap-2">
                    {status === 'done' ? (
                      <CheckCircle2 className="size-4 shrink-0 text-emerald-500" />
                    ) : status === 'checking' || status === 'uploading' ? (
                      <LoaderCircle className="size-4 shrink-0 animate-spin text-muted-foreground" />
                    ) : (
                      <FileText className="size-4 shrink-0 text-muted-foreground" />
                    )}
                    <span
                      className="min-w-0 flex-1 truncate text-sm font-medium"
                      title={file.name}
                    >
                      {file.name}
                    </span>
                    <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                      {file.size >= 1048576
                        ? (file.size / 1048576).toFixed(1) + ' MB'
                        : Math.ceil(file.size / 1024) + ' KB'}
                    </span>
                    {status !== 'done' && (
                      <Button
                        size="icon"
                        variant="ghost"
                        className="-mr-1 size-7 text-muted-foreground"
                        aria-label={t('knowledge.documentsTab.removeFile', {
                          name: file.name,
                        })}
                        disabled={busy}
                        onClick={() =>
                          setItems((rows) =>
                            rows.filter((row) => row.id !== id),
                          )
                        }
                      >
                        <X />
                      </Button>
                    )}
                  </div>
                  {(status === 'checking' ||
                    status === 'uploading' ||
                    status === 'done') && (
                    <div
                      role="status"
                      className="text-xs text-muted-foreground"
                    >
                      {t(
                        status === 'checking'
                          ? 'knowledge.documentsTab.checkingFile'
                          : status === 'uploading'
                            ? 'knowledge.documentsTab.uploadingFile'
                            : 'knowledge.documentsTab.submitted',
                      )}
                    </div>
                  )}
                  {error && <UploadAlert error={error} />}
                  {retry && (
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy}
                      onClick={() => {
                        if (status === 'checkFailed') {
                          update(id, { status: 'checking', error: undefined });
                          void prepare([item]);
                        } else void submit([item]);
                      }}
                    >
                      {t('common.retry')}
                    </Button>
                  )}
                </li>
              );
            })}
          </ul>
          {showConversion && (
            <div className="flex items-start justify-between gap-4">
              <div className="space-y-1">
                <label
                  htmlFor="kb-convert-to-markdown"
                  className="cursor-pointer text-sm font-medium"
                >
                  {t('knowledge.documentsTab.convertToMarkdown')}
                </label>
                <p
                  id="kb-conversion-hint"
                  className="text-xs leading-relaxed text-muted-foreground"
                >
                  {t('knowledge.documentsTab.convertToMarkdownHint')}
                </p>
              </div>
              <Switch
                id="kb-convert-to-markdown"
                aria-describedby="kb-conversion-hint"
                checked={convertToMarkdown}
                onCheckedChange={setConvertToMarkdown}
                disabled={busy}
                className="mt-0.5"
              />
            </div>
          )}
          <div className="flex flex-wrap items-center justify-end gap-2">
            {batch && submitting && (
              <span
                role="status"
                className="me-auto text-xs tabular-nums text-muted-foreground"
              >
                {t('knowledge.documentsTab.batchProgress', {
                  done: submitted,
                  total: items.length,
                })}
              </span>
            )}
            <Button
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => setItems([])}
            >
              {t('knowledge.documentsTab.cancelUpload')}
            </Button>
            {(ready.length > 0 || submitting) && (
              <Button
                size="sm"
                disabled={busy}
                onClick={() => void submit(ready)}
              >
                {submitting && <LoaderCircle className="size-4 animate-spin" />}
                {t('knowledge.documentsTab.confirmUpload')}
                {batch && !submitting && ' (' + ready.length + ')'}
              </Button>
            )}
          </div>
        </>
      )}
    </div>
  );
}
