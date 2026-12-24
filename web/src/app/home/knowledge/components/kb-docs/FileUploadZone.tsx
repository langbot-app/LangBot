import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { CircleAlert, CloudUpload, FileText, LoaderCircle } from 'lucide-react';
import CopyableId from '@/components/CopyableId';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Button } from '@/components/ui/button';
import { httpClient } from '@/app/infra/http/HttpClient';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import type { CustomApiError, I18nObject } from '@/app/infra/entities/common';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { cn } from '@/lib/utils';
import { documentType, langRAGCanParse, uploadFormats } from './upload-formats';

interface FileUploadZoneProps {
  kbId: string;
  workspaceUuid: string;
  isLangRAG: boolean;
  ragEngineName?: I18nObject;
  ragEngineCapabilities?: string[];
  onUploadSuccess: (fileUuid: string | undefined, active: boolean) => void;
}

interface Upload {
  file: File;
  options: { id: string; name: string }[];
  parser: string;
}

export default function FileUploadZone({
  kbId,
  workspaceUuid,
  isLangRAG,
  ragEngineName,
  ragEngineCapabilities,
  onUploadSuccess,
}: FileUploadZoneProps) {
  const { t, i18n } = useTranslation();
  const [isDragOver, setIsDragOver] = useState(false);
  const [pending, setPending] = useState<Upload | null>(null);
  const [busy, setBusy] = useState<'checking' | 'uploading' | null>(null);
  const [error, setError] = useState<{
    title: string;
    message: string;
    code?: string | number;
    requestId?: string;
  } | null>(null);
  const [parserTypes, setParserTypes] = useState<string[]>([]);
  const active = useRef(true);

  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);

  // Offer the formats of installed parsers. Each file is checked again later,
  // so a failed lookup only leaves the picker with the built-in formats.
  useEffect(() => {
    let current = true;
    httpClient
      .listParsers()
      .then(({ parsers }) => {
        if (current)
          setParserTypes(parsers.flatMap((p) => p.supported_mime_types ?? []));
      })
      .catch(() => {});
    return () => {
      current = false;
    };
  }, [workspaceUuid]);

  function rejectFile(message: string) {
    setError({ title: t('knowledge.documentsTab.checkFailed'), message });
  }

  function fail(title: string, cause: unknown) {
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
    setBusy(null);
    setError({
      title,
      message,
      code: code === -1 ? undefined : code,
      requestId,
    });
    if (!active.current) {
      toast.error(title, {
        description: [message, code, requestId].filter(Boolean).join(' · '),
      });
    }
  }

  async function submit({ file, parser }: Upload) {
    setError(null);
    setBusy('uploading');
    let title = t('knowledge.documentsTab.transferFailed');
    try {
      const { file_id } = await httpClient.uploadDocumentFile(file, {
        workspaceUuid,
      });
      title = t('knowledge.documentsTab.importFailed');
      const result = await httpClient.addKnowledgeBaseFile(
        kbId,
        file_id,
        parser === 'builtin' ? undefined : parser,
        workspaceUuid,
      );
      toast.success(
        t('knowledge.documentsTab.uploadSuccess', { name: file.name }),
      );
      onUploadSuccess(result.file_uuid, active.current);
    } catch (cause) {
      fail(title, cause);
    }
  }

  async function prepare(file: File) {
    setError(null);
    setBusy('checking');
    setPending({ file, options: [], parser: '' });
    try {
      if (
        /\.pdf$/i.test(file.name) &&
        (await file.slice(0, 5).text()) !== '%PDF-'
      ) {
        setBusy(null);
        setPending(null);
        rejectFile(t('knowledge.documentsTab.invalidPdf'));
        return;
      }
      // Without a type the endpoint lists every parser, matching or not.
      const type = documentType(file);
      const { parsers } = type
        ? await httpClient.listParsers(type)
        : { parsers: [] };
      // Other engines validate formats themselves.
      const builtIn =
        ragEngineCapabilities?.includes('doc_parsing') &&
        (!isLangRAG || (await langRAGCanParse(file)));
      if (!active.current) return;
      const options = parsers.map((parser) => ({
        id: parser.plugin_id,
        name: extractI18nObject(parser.name),
      }));
      if (builtIn) {
        options.unshift({
          id: 'builtin',
          name: ragEngineName
            ? extractI18nObject(ragEngineName)
            : t('knowledge.documentsTab.builtInParser'),
        });
      }
      const upload = { file, options, parser: options[0]?.id ?? '' };
      setPending(upload);
      if (options.length === 1) {
        void submit(upload);
      } else {
        setBusy(null);
      }
    } catch (cause) {
      fail(t('knowledge.documentsTab.checkFailed'), cause);
    }
  }

  function select(files: FileList | null) {
    if (!files?.length || pending) return;
    if (files.length > 1) {
      rejectFile(t('knowledge.documentsTab.singleFileOnly'));
    } else if (!files[0].size) {
      rejectFile(t('knowledge.documentsTab.emptyFile'));
    } else if (files[0].size > 10 * 1024 * 1024) {
      rejectFile(t('knowledge.documentsTab.fileSizeExceeded'));
    } else {
      void prepare(files[0]);
    }
  }

  // A parser can extract text, but cannot replace the knowledge engine that indexes it.
  if (isLangRAG && !ragEngineCapabilities?.includes('doc_ingestion')) {
    return (
      <Alert className="border-destructive/25 bg-destructive/5 [&>svg]:text-destructive">
        <CircleAlert aria-hidden="true" />
        <AlertTitle className="line-clamp-none font-semibold">
          {t('knowledge.documentsTab.langragUnavailable')}
        </AlertTitle>
        <AlertDescription className="gap-2">
          <p>{t('knowledge.documentsTab.langragRecovery')}</p>
          <Link
            to="/home/add-extension"
            className="font-medium text-primary underline underline-offset-4"
          >
            {t('sidebar.pluginMarket')}
          </Link>
        </AlertDescription>
      </Alert>
    );
  }

  const formats = uploadFormats(parserTypes);
  const separator = /^(zh|ja)/.test(i18n.language) ? '、' : ', ';
  const unsupported = pending && !busy && !error && !pending.options.length;

  return (
    <div className="min-w-0 space-y-4">
      {!pending ? (
        <label
          className={cn(
            'relative flex min-h-40 cursor-pointer flex-col items-center justify-center gap-2 rounded-lg border border-dashed px-4 py-6 text-center transition-colors has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring',
            isDragOver
              ? 'border-primary bg-primary/5'
              : 'border-muted-foreground/40 bg-muted/20 hover:bg-muted/50',
          )}
          onDragOver={(event) => {
            event.preventDefault();
            setIsDragOver(true);
          }}
          onDragLeave={() => setIsDragOver(false)}
          onDrop={(event) => {
            event.preventDefault();
            setIsDragOver(false);
            select(event.dataTransfer.files);
          }}
        >
          <CloudUpload
            className="mb-1 size-6 text-muted-foreground"
            aria-hidden="true"
          />
          <span className="text-sm font-medium">
            {t('knowledge.documentsTab.dragAndDrop')}
          </span>
          <span className="text-xs text-muted-foreground">
            {t('knowledge.documentsTab.supportedFormats', {
              formats: formats.labels.join(separator),
            })}
          </span>
          <input
            type="file"
            id="file-upload"
            className="absolute inset-0 size-full cursor-pointer opacity-0"
            accept={formats.accept}
            onChange={(event) => {
              select(event.target.files);
              event.target.value = '';
            }}
          />
        </label>
      ) : (
        <div className="space-y-4">
          <div
            role="status"
            className="flex min-w-0 items-center gap-3 rounded-md bg-muted/50 p-3"
          >
            {busy ? (
              <LoaderCircle
                className="size-5 shrink-0 animate-spin text-muted-foreground"
                aria-hidden="true"
              />
            ) : (
              <FileText
                className="size-5 shrink-0 text-muted-foreground"
                aria-hidden="true"
              />
            )}
            <div className="min-w-0 text-sm">
              <p className="truncate font-medium" title={pending.file.name}>
                {pending.file.name}
              </p>
              {busy && (
                <p className="text-muted-foreground">
                  {t(
                    busy === 'checking'
                      ? 'knowledge.documentsTab.checkingFile'
                      : 'knowledge.documentsTab.uploadingFile',
                  )}
                </p>
              )}
            </div>
          </div>
          {unsupported && (
            <div className="text-sm" role="alert">
              <p>
                {t(
                  isLangRAG && /\.doc$/i.test(pending.file.name)
                    ? 'knowledge.documentsTab.convertDoc'
                    : 'knowledge.documentsTab.noParserAvailable',
                )}
              </p>
              <Link
                to="/home/add-extension"
                className="mt-1 inline-block text-primary hover:underline"
              >
                {t('knowledge.documentsTab.installParserHint')}
              </Link>
            </div>
          )}
          {!busy && pending.options.length > 1 && (
            <div className="space-y-2 text-sm">
              <label htmlFor="document-parser">
                {t('knowledge.documentsTab.selectParser')}
              </label>
              <Select
                value={pending.parser}
                onValueChange={(parser) => setPending({ ...pending, parser })}
              >
                <SelectTrigger id="document-parser" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {pending.options.map((option) => (
                    <SelectItem key={option.id} value={option.id}>
                      {option.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}
        </div>
      )}
      {error && (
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
      )}
      {pending && !busy && (
        <div className="flex justify-end gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              setPending(null);
              setError(null);
            }}
          >
            {t('knowledge.documentsTab.cancelUpload')}
          </Button>
          {!unsupported && (
            <Button
              size="sm"
              onClick={() =>
                pending.parser ? submit(pending) : prepare(pending.file)
              }
            >
              {t(
                error ? 'common.retry' : 'knowledge.documentsTab.confirmUpload',
              )}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
