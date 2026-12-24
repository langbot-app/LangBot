import { useCallback, useEffect, useRef, useState } from 'react';
import {
  CheckCircle2,
  CircleAlert,
  CloudUpload,
  FilePlus2,
  FileText,
  LoaderCircle,
  SlidersHorizontal,
  X,
} from 'lucide-react';
import CopyableId from '@/components/CopyableId';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import RunnerSelect, {
  InstalledRunnerContent,
} from '@/app/home/agents/components/RunnerSelect';
import { useCurrentWorkspace } from '@/app/infra/http';
import type { KnowledgeEngineInfo, ParserInfo } from '@/app/infra/entities/api';
import { Button } from '@/components/ui/button';
import { httpClient } from '@/app/infra/http/HttpClient';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import type { CustomApiError } from '@/app/infra/entities/common';
import { cn } from '@/lib/utils';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { documentType, langRAGCanParse, uploadFormats } from './upload-formats';

interface FileUploadZoneProps {
  kbId: string;
  workspaceUuid: string;
  isLangRAG: boolean;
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

function parserOption(option: ParserInfo, enginePluginId?: string | null) {
  const builtin = option.plugin_id === 'builtin';
  return {
    // The engine's parser keeps the builtin value for uploads.
    name: builtin ? 'builtin' : `plugin:${option.plugin_id}`,
    iconPluginId: builtin ? enginePluginId : undefined,
    label: option.name,
    description: option.description && extractI18nObject(option.description),
  };
}

function canChooseParser(item: Upload) {
  return item.status === 'ready' || item.status === 'failed';
}

function BatchParser({
  rows,
  enginePluginId,
  onChange,
}: {
  rows: Upload[];
  enginePluginId?: string | null;
  onChange: (parser: string) => void;
}) {
  const { t } = useTranslation();
  const [first, ...rest] = rows;
  const common = first.options.filter((parser) =>
    rest.every((row) =>
      row.options.some((option) => option.plugin_id === parser.plugin_id),
    ),
  );
  if (!common.length)
    return (
      <p className="text-sm text-muted-foreground">
        {t('knowledge.documentsTab.noCommonParser')}
      </p>
    );

  const value = rest.every((row) => row.parser === first.parser)
    ? first.parser
    : '';
  const label = t('knowledge.documentsTab.batchParser');
  return (
    <div className="flex min-w-0 flex-col gap-1.5 @[23rem]:flex-row @[23rem]:items-center @[23rem]:gap-3">
      <span className="shrink-0 text-sm font-medium">{label}</span>
      <Select value={value} onValueChange={onChange}>
        <SelectTrigger
          aria-label={label}
          className="w-full min-w-0 *:data-[slot=select-value]:min-w-0"
        >
          <SelectValue placeholder={t('knowledge.documentsTab.mixedParsers')} />
        </SelectTrigger>
        <SelectContent className="z-[70] w-[var(--radix-select-trigger-width)]">
          {common.map((option) => (
            <SelectItem
              key={option.plugin_id}
              value={option.plugin_id}
              className="[&>span:last-child]:min-w-0"
            >
              <InstalledRunnerContent
                usage="parser"
                option={parserOption(option, enginePluginId)}
              />
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}

function FileParser({
  item,
  enginePluginId,
  disabled,
  resume,
  onInstall,
  onChange,
  batch,
}: {
  item: Upload;
  enginePluginId?: string | null;
  disabled: boolean;
  resume: boolean;
  batch: boolean;
  onInstall: (id: number, file: File, parser: ParserInfo) => void;
  onChange: (parser: string) => void;
}) {
  const { t } = useTranslation();
  const { file, id, parser, options } = item;
  const installed = useCallback(
    (value: ParserInfo) => onInstall(id, file, value),
    [id, file, onInstall],
  );
  const label = t('knowledge.documentsTab.selectParser');
  return (
    <RunnerSelect
      usage="parser"
      label={batch ? label + ' · ' + file.name : label}
      installScope="knowledge-document-parser"
      resumeInstall={resume}
      disabled={disabled}
      options={options.map((option) => parserOption(option, enginePluginId))}
      value={parser && parser !== 'builtin' ? `plugin:${parser}` : parser}
      onValueChange={(value) => onChange(value.replace(/^plugin:/, ''))}
      onParserInstalled={installed}
    />
  );
}

export default function FileUploadZone({
  kbId,
  workspaceUuid,
  isLangRAG,
  ragEngine,
  onUploadSuccess,
  onSubmitting,
}: FileUploadZoneProps) {
  const { t, i18n } = useTranslation();
  const account = useCurrentWorkspace()?.membership.account_uuid;
  const [isDragOver, setIsDragOver] = useState(false);
  const [items, setItems] = useState<Upload[]>([]);
  const [showParsers, setShowParsers] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const nextId = useRef(0);
  const [installed, setInstalled] = useState<ParserInfo[]>([]);
  const builtinLabel = t('knowledge.documentsTab.builtInParser');
  const builtin: ParserInfo = {
    plugin_id: 'builtin',
    name: ragEngine?.name ?? { en_US: builtinLabel, zh_Hans: builtinLabel },
    supported_mime_types: [],
  };
  const canParse = ragEngine?.capabilities?.includes('doc_parsing');
  const active = useRef(true);

  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);

  // These labels are hints only. The file picker must also allow formats
  // that need a new parser, since installation follows file selection.
  useEffect(() => {
    let current = true;
    httpClient
      .listParsers()
      .then(({ parsers = [] }) => {
        if (current) setInstalled(parsers);
      })
      .catch(() => {});
    return () => {
      current = false;
    };
  }, [workspaceUuid]);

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
    const lookups = new Map<string, Promise<ParserInfo[]>>();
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
              : '';
        if (message) {
          update(id, { status: 'invalid', error: { title, message } });
          continue;
        }
        const type = documentType(file);
        if (type && !lookups.has(type)) {
          lookups.set(
            type,
            httpClient.listParsers(type).then(({ parsers }) => parsers ?? []),
          );
        }
        const parsers = (await lookups.get(type)) ?? [];
        const builtIn =
          canParse && (!isLangRAG || (await langRAGCanParse(file)));
        const options = builtIn ? [builtin, ...parsers] : parsers;
        const previous = lastParser(
          parserPreferenceKey(file, workspaceUuid, account),
        );
        const match = options.find((option) => option.plugin_id === previous);
        update(id, {
          status: 'ready',
          options,
          parser: match?.plugin_id ?? options[0]?.plugin_id ?? '',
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
  const ready = items.filter((item) => item.status === 'ready' && item.parser);
  const submitted = items.filter((item) => item.status === 'done').length;
  const editable = items.filter(canChooseParser);
  const firstPicker = editable.find((item) => showParsers || !item.parser);

  function chooseParser(parser: string, id?: number) {
    setItems((rows) =>
      rows.map((row) => {
        if (
          !canChooseParser(row) ||
          (id !== undefined && id !== row.id) ||
          row.parser === parser ||
          !row.options.some((option) => option.plugin_id === parser)
        )
          return row;
        return { ...row, parser, status: 'ready', error: undefined };
      }),
    );
  }

  function select(files: FileList | null) {
    if (!files?.length || busy) return;
    if (!items.length) setShowParsers(false);
    const rows = Array.from(files, (file): Upload => ({
      id: nextId.current++,
      file,
      status: 'checking',
      options: [],
      parser: '',
    }));
    setItems((current) =>
      current.length === 1 && current[0].status === 'invalid'
        ? rows
        : [...current, ...rows],
    );
    void prepare(rows);
  }

  // Each request uses its own file and parser. Failed rows stay editable;
  // successful submissions are excluded from every subsequent retry.
  async function submit(rows: Upload[]) {
    if (busy || !rows.length) return;
    setSubmitting(true);
    onSubmitting(true);
    let count = 0;
    let lastUuid: string | undefined;
    try {
      for (const { id, file, parser } of rows) {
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
            parser === 'builtin' ? undefined : parser,
            workspaceUuid,
          );
          rememberParser(
            parserPreferenceKey(file, workspaceUuid, account),
            parser,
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

  const parserInstalled = useCallback(
    (id: number, file: File, parser: ParserInfo) => {
      if (!active.current) return;
      setInstalled((current) => [
        ...current.filter((p) => p.plugin_id !== parser.plugin_id),
        parser,
      ]);
      const supports = (target: File) =>
        !!parser.supported_mime_types?.includes(documentType(target));
      if (supports(file)) toast.success(t('plugins.installSuccess'));
      else toast.info(t('knowledge.parserMismatch', { name: file.name }));
      setItems((current) =>
        current.map((row) => {
          if (!canChooseParser(row) || !supports(row.file)) return row;
          return {
            ...row,
            options: [
              ...row.options.filter((p) => p.plugin_id !== parser.plugin_id),
              parser,
            ],
            parser:
              row.id === id || !row.parser ? parser.plugin_id : row.parser,
          };
        }),
      );
    },
    [t],
  );

  const formats = uploadFormats(
    installed.flatMap((p) => p.supported_mime_types ?? []),
  );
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
          {showParsers && !busy && editable.length > 1 && (
            <BatchParser
              rows={editable}
              enginePluginId={ragEngine?.plugin_id}
              onChange={chooseParser}
            />
          )}
          <ul className="max-h-[min(50dvh,26rem)] divide-y overflow-y-auto overscroll-contain rounded-lg border">
            {items.map((item) => {
              const { id, file, status, error } = item;
              const needsParser = status === 'ready' && !item.parser;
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
                  {needsParser && (
                    <p
                      role="alert"
                      className="text-sm text-amber-700 dark:text-amber-400"
                    >
                      {t(
                        isLangRAG && /\.doc$/i.test(file.name)
                          ? 'knowledge.documentsTab.convertDoc'
                          : 'knowledge.documentsTab.noParserAvailable',
                      )}
                    </p>
                  )}
                  {(needsParser || (showParsers && canChooseParser(item))) && (
                    <div className="flex min-w-0 flex-col gap-1.5 @[21rem]:flex-row @[21rem]:items-start @[21rem]:gap-3">
                      <span className="shrink-0 text-sm text-muted-foreground @[21rem]:leading-9">
                        {t('market.componentName.Parser')}
                      </span>
                      <FileParser
                        item={item}
                        enginePluginId={ragEngine?.plugin_id}
                        batch={batch}
                        disabled={busy}
                        resume={firstPicker?.id === id}
                        onInstall={parserInstalled}
                        onChange={(parser) => chooseParser(parser, id)}
                      />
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
          <div className="flex flex-wrap items-center justify-end gap-2">
            {!submitting && editable.some((item) => item.parser) && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="me-auto -ms-2 text-xs text-muted-foreground hover:text-foreground aria-expanded:bg-muted aria-expanded:text-foreground"
                aria-expanded={showParsers}
                disabled={checking}
                onClick={() => setShowParsers((open) => !open)}
              >
                <SlidersHorizontal className="size-3.5" />
                {t('knowledge.documentsTab.parserSettings')}
              </Button>
            )}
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
