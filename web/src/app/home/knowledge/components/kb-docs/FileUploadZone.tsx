import { useCallback, useEffect, useRef, useState } from 'react';
import { CircleAlert, CloudUpload, FileText, LoaderCircle } from 'lucide-react';
import CopyableId from '@/components/CopyableId';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import RunnerSelect from '@/app/home/agents/components/RunnerSelect';
import { useCurrentWorkspace } from '@/app/infra/http';
import type { ParserInfo } from '@/app/infra/entities/api';
import { Button } from '@/components/ui/button';
import { httpClient } from '@/app/infra/http/HttpClient';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import type { CustomApiError, I18nObject } from '@/app/infra/entities/common';
import { cn } from '@/lib/utils';
import { extractI18nObject } from '@/i18n/I18nProvider';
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
  options: ParserInfo[];
  parser: string;
}

// Store only a format and plugin ID, never a filename or document content.
function parserPreferenceKey(
  file: File,
  workspaceUuid: string,
  account?: string,
) {
  const format =
    documentType(file) ||
    file.name.toLowerCase().match(/\.[a-z0-9]{1,12}$/)?.[0];
  if (!format || !account) return null;
  return `langbot:parser:${workspaceUuid}:${account}:${format}`;
}

function lastParser(key: string | null) {
  try {
    return key && localStorage.getItem(key);
  } catch {
    return null;
  }
}

function rememberParser(key: string | null, parser: string) {
  try {
    if (key) localStorage.setItem(key, parser);
  } catch {
    // Local preferences are optional in browsers with storage disabled.
  }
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
  const account = useCurrentWorkspace()?.membership.account_uuid;
  const [isDragOver, setIsDragOver] = useState(false);
  const [pending, setPending] = useState<Upload | null>(null);
  const [busy, setBusy] = useState<'checking' | 'uploading' | null>(null);
  const [error, setError] = useState<{
    title: string;
    message: string;
    code?: string | number;
    requestId?: string;
  } | null>(null);
  const [installed, setInstalled] = useState<ParserInfo[]>([]);
  const [preferred, setPreferred] = useState('');
  const [loadingParsers, setLoadingParsers] = useState(true);
  const builtinLabel = t('knowledge.documentsTab.builtInParser');
  const builtin: ParserInfo = {
    plugin_id: 'builtin',
    name: ragEngineName ?? { en_US: builtinLabel, zh_Hans: builtinLabel },
    supported_mime_types: [],
  };
  const canParse = ragEngineCapabilities?.includes('doc_parsing');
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
      .then(({ parsers = [] }) => {
        if (current) setInstalled(parsers);
      })
      .catch(() => {})
      .finally(() => {
        if (current) setLoadingParsers(false);
      });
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
      rememberParser(parserPreferenceKey(file, workspaceUuid, account), parser);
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
      const { parsers = [] } = type
        ? await httpClient.listParsers(type)
        : { parsers: [] };
      // Other engines validate formats themselves.
      const builtIn = canParse && (!isLangRAG || (await langRAGCanParse(file)));
      if (!active.current) return;
      const options = builtIn ? [builtin, ...parsers] : parsers;
      const previous = lastParser(
        parserPreferenceKey(file, workspaceUuid, account),
      );
      const match =
        options.find((option) => option.plugin_id === preferred) ??
        options.find((option) => option.plugin_id === previous);
      const upload = {
        file,
        options,
        parser: match?.plugin_id ?? options[0]?.plugin_id ?? '',
      };
      setPending(upload);
      if (
        options.length === 1 &&
        (!preferred || match?.plugin_id === preferred)
      ) {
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

  const currentUpload = useRef(pending);
  currentUpload.current = pending;
  const parserInstalled = useCallback(
    (parser: ParserInfo) => {
      if (!active.current) return;
      const pending = currentUpload.current;
      setInstalled((current) => [
        ...current.filter((p) => p.plugin_id !== parser.plugin_id),
        parser,
      ]);
      if (!pending) {
        setPreferred(parser.plugin_id);
        toast.success(t('plugins.installSuccess'));
        return;
      }
      // Marketplace metadata only identifies the component. Check the registered
      // parser's formats before offering it for the pending file.
      const type = documentType(pending.file);
      if (!type || !parser.supported_mime_types?.includes(type)) {
        toast.info(t('knowledge.parserMismatch', { name: pending.file.name }));
        return;
      }
      toast.success(t('plugins.installSuccess'));
      setPending({
        ...pending,
        options: [
          ...pending.options.filter((p) => p.plugin_id !== parser.plugin_id),
          parser,
        ],
        parser: parser.plugin_id,
      });
    },
    [t],
  );

  const options =
    pending?.options ?? (canParse ? [builtin, ...installed] : installed);
  const selected = pending?.parser ?? preferred;
  const formats = uploadFormats(
    installed.flatMap((p) => p.supported_mime_types ?? []),
  );
  const separator = /^(zh|ja)/.test(i18n.language) ? '、' : ', ';
  const unsupported = pending && !busy && !error && !pending.options.length;

  return (
    <div className="min-w-0 space-y-4">
      {!pending ? (
        <label
          className={cn(
            'relative flex min-h-32 cursor-pointer flex-col items-center justify-center gap-1.5 rounded-lg border border-dashed px-4 py-5 text-center transition-colors has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring',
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
            </div>
          )}
        </div>
      )}
      {!busy && (!error || pending?.parser) && (
        <div className="flex min-w-0 items-start gap-3">
          <span className="shrink-0 text-sm font-medium leading-9">
            {t('market.componentName.Parser')}
          </span>
          <RunnerSelect
            usage="parser"
            label={t('knowledge.documentsTab.selectParser')}
            installScope="knowledge-document-parser"
            disabled={loadingParsers && !options.length}
            options={options.map((parser) => ({
              name:
                parser.plugin_id === 'builtin'
                  ? 'builtin'
                  : `plugin:${parser.plugin_id}`,
              label: parser.name,
              description:
                parser.description && extractI18nObject(parser.description),
            }))}
            value={
              selected && selected !== 'builtin'
                ? `plugin:${selected}`
                : selected
            }
            onValueChange={(value) => {
              const parser = value.replace(/^plugin:/, '');
              if (pending) setPending({ ...pending, parser });
              else setPreferred(parser);
            }}
            onParserInstalled={parserInstalled}
          />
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
