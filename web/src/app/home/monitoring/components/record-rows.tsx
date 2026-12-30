import { type ReactNode, useId } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowRight,
  ChevronDown,
  ChevronRight,
  CircleAlert,
} from 'lucide-react';
import { uiLocale } from '@/i18n/locale';
import { cn } from '@/lib/utils';
import type { ErrorLog, ModelCall } from '../types/monitoring';

type Fields = [string, string | undefined][];

export function RecordDisclosure({
  title,
  timestamp,
  context,
  preview,
  expanded,
  toggle,
  fields,
  open,
  children,
}: {
  title: ReactNode;
  timestamp: Date;
  context: ReactNode;
  preview: ReactNode;
  expanded: boolean;
  toggle: () => void;
  fields: Fields;
  open?: () => void;
  children?: ReactNode;
}) {
  const { t } = useTranslation();
  const id = useId();
  return (
    <li className="min-w-0 text-sm wrap-anywhere">
      <div className="relative rounded-xl hover:bg-muted/60">
        <button
          type="button"
          onClick={toggle}
          aria-expanded={expanded}
          aria-controls={expanded ? id : undefined}
          className={cn(
            'grid w-full cursor-pointer grid-cols-[1rem_minmax(0,1fr)] items-start gap-x-2 gap-y-1 rounded-xl px-2 py-3 text-left focus-visible:outline-ring @lg/monitoring:px-3 @lg/monitoring:py-4',
            open && 'pr-11 @lg/monitoring:pr-14',
          )}
        >
          <ChevronDown
            aria-hidden
            className={cn(
              'mt-0.5 size-4 text-muted-foreground',
              !expanded && '-rotate-90',
            )}
          />
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            {title}
            <time className="text-xs text-muted-foreground tabular-nums @lg/monitoring:ml-auto">
              {timestamp.toLocaleString(uiLocale())}
            </time>
          </span>
          {context && (
            <span className="col-start-2 text-xs leading-5 text-muted-foreground">
              {context}
            </span>
          )}
          {preview && (
            <span
              className={cn(
                'col-start-2 whitespace-pre-wrap',
                !expanded && 'line-clamp-2',
              )}
            >
              {preview}
            </span>
          )}
        </button>
        {open && (
          <button
            type="button"
            className="absolute top-2 right-1 grid size-8 cursor-pointer place-items-center rounded-xl text-(--lb-link) hover:bg-(--lb-selection) focus-visible:outline-ring @lg/monitoring:top-2.5 @lg/monitoring:right-3"
            onClick={open}
            title={t('monitoring.messageList.viewConversation')}
            aria-label={t('monitoring.messageList.viewConversation')}
          >
            <ArrowRight className="size-4" />
          </button>
        )}
      </div>
      {expanded && (
        <div
          className="mb-3 space-y-4 rounded-xl bg-muted/65 p-4 @lg/monitoring:ml-9"
          id={id}
        >
          <dl className="grid gap-x-6 gap-y-3 text-sm @lg/monitoring:grid-cols-2 @3xl/monitoring:grid-cols-3">
            {fields.map(
              ([label, value]) =>
                value && (
                  <div key={label} className="min-w-0">
                    <dt className="mb-1 text-xs text-muted-foreground">
                      {label}
                    </dt>
                    <dd className="select-text">{value}</dd>
                  </div>
                ),
            )}
          </dl>
          {children}
        </div>
      )}
    </li>
  );
}

export function ErrorRow({
  error,
  expanded,
  toggle,
  onOpen,
}: {
  error: ErrorLog;
  expanded: boolean;
  toggle: () => void;
  onOpen: (id: string) => void;
}) {
  const { t } = useTranslation();
  const { messageId } = error;
  return (
    <RecordDisclosure
      title={
        <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-destructive">
          <CircleAlert className="size-4 shrink-0" />
          {error.errorType || t('monitoring.errors.errorMessage')}
        </span>
      }
      timestamp={error.timestamp}
      context={[error.botName, error.pipelineName].filter(Boolean).join(' → ')}
      preview={error.errorMessage}
      fields={[
        [t('monitoring.feedback.streamId'), messageId],
        [t('monitoring.sessions.sessionId'), error.sessionId],
        [t('monitoring.messageList.bot'), error.botName],
        [t('monitoring.filters.processor'), error.pipelineName],
      ]}
      open={messageId ? () => onOpen(messageId) : undefined}
      expanded={expanded}
      toggle={toggle}
    >
      {error.stackTrace && (
        <section>
          <h4 className="mb-2 font-medium">
            {t('monitoring.errors.stackTrace')}
          </h4>
          <pre className="max-h-60 overflow-auto rounded-lg bg-background p-3 text-xs whitespace-pre-wrap">
            {error.stackTrace}
          </pre>
        </section>
      )}
    </RecordDisclosure>
  );
}

export function ModelCallRow({
  call,
  knowledgeName,
  onOpen,
}: {
  call: ModelCall;
  knowledgeName?: string;
  onOpen: (id: string) => void;
}) {
  const { t } = useTranslation();
  const { messageId, tokens } = call;
  const llm = call.modelType === 'llm';
  const metrics: [string, number | string | undefined][] = llm
    ? [
        [t('monitoring.llmCalls.inputTokens'), tokens?.input],
        [t('monitoring.llmCalls.outputTokens'), tokens?.output],
        [t('monitoring.llmCalls.totalTokens'), tokens?.total],
      ]
    : [
        [t('monitoring.embeddingCalls.promptTokens'), call.promptTokens],
        [t('monitoring.embeddingCalls.totalTokens'), call.totalTokens],
        [t('monitoring.embeddingCalls.inputCount'), call.inputCount],
      ];
  metrics.push([
    t('monitoring.llmCalls.duration'),
    call.duration == null ? undefined : call.duration + ' ms',
  ]);
  if (call.cost != null)
    metrics.push([t('monitoring.llmCalls.cost'), '$' + call.cost.toFixed(4)]);
  return (
    <li
      className={cn(
        'relative grid min-w-0 gap-1.5 rounded-xl px-2 py-3 text-sm wrap-anywhere @lg/monitoring:px-3 @lg/monitoring:py-4',
        messageId && 'pr-9 hover:bg-muted/60 @lg/monitoring:pr-11',
      )}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="font-semibold">{call.modelName}</span>
        <span className="rounded-lg bg-(--lb-selection) px-2 py-0.5 text-xs text-(--lb-link)">
          {llm
            ? t('monitoring.modelCalls.llmModel')
            : t('monitoring.modelCalls.embeddingModel')}
          {!llm &&
            call.callType &&
            ' · ' +
              t(
                call.callType === 'retrieve'
                  ? 'monitoring.modelCalls.retrieveCall'
                  : 'monitoring.modelCalls.embeddingCall',
              )}
        </span>
        <span
          className={cn(
            'text-xs font-medium',
            call.status === 'success'
              ? 'text-emerald-700 dark:text-emerald-400'
              : 'text-destructive',
          )}
        >
          {t(
            call.status === 'success'
              ? 'monitoring.pipelineTrace.success'
              : 'monitoring.pipelineTrace.error',
          )}
        </span>
        <time className="text-xs text-muted-foreground tabular-nums @lg/monitoring:ml-auto">
          {call.timestamp.toLocaleString(uiLocale())}
        </time>
      </div>
      {(call.botName || call.pipelineName) && (
        <div>
          {[call.botName, call.pipelineName].filter(Boolean).join(' → ')}
        </div>
      )}
      {call.knowledgeBaseId && (
        <p className="text-xs text-muted-foreground">
          {t('monitoring.embeddingCalls.knowledgeBase')}{' '}
          <span title={call.knowledgeBaseId}>
            {knowledgeName || call.knowledgeBaseId}
          </span>
        </p>
      )}
      {call.queryText && (
        <p className="line-clamp-2">
          <span className="text-muted-foreground">
            {t('monitoring.embeddingCalls.queryText')}{' '}
          </span>
          {call.queryText}
        </p>
      )}
      <dl className="flex flex-wrap gap-x-4 gap-y-1 text-xs leading-5 tabular-nums">
        {metrics.map(
          ([label, value]) =>
            value != null && (
              <div key={label} className="flex gap-1.5">
                <dt className="text-muted-foreground">{label}</dt>
                <dd>{value}</dd>
              </div>
            ),
        )}
      </dl>
      {call.errorMessage && (
        <p className="text-destructive">{call.errorMessage}</p>
      )}
      {messageId && (
        <button
          type="button"
          className="absolute inset-0 flex w-full cursor-pointer items-center justify-end rounded-xl px-2 text-muted-foreground hover:text-(--lb-link) focus-visible:-outline-offset-2 focus-visible:outline-ring"
          aria-label={[
            t('monitoring.messageList.viewConversation'),
            call.modelName,
            call.timestamp.toLocaleString(uiLocale()),
          ].join(' · ')}
          title={t('monitoring.feedback.streamId') + ' ' + messageId}
          onClick={() => onOpen(messageId)}
        >
          <ChevronRight className="size-4" />
        </button>
      )}
    </li>
  );
}
