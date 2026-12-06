import { useTranslation } from 'react-i18next';
import { ShieldCheck } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import type { WebhookRequestPreview } from '@/app/infra/entities/api/monitoring-executions';
import { formatRunDuration } from '@/app/home/agents/components/processor-run-timing';

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** Badge of the HTTP status LangBot returned to a webhook caller. */
export function HttpStatusBadge({ status }: { status: number | null }) {
  const { t } = useTranslation();
  if (status == null) return null;
  const tone =
    status >= 500
      ? 'border-red-200/70 bg-red-50/70 text-red-700 dark:border-red-800/50 dark:bg-red-950/30 dark:text-red-300'
      : status >= 400
        ? 'border-amber-200/70 bg-amber-50/70 text-amber-700 dark:border-amber-800/50 dark:bg-amber-950/30 dark:text-amber-300'
        : 'border-emerald-200/70 bg-emerald-50/70 text-emerald-700 dark:border-emerald-800/50 dark:bg-emerald-950/30 dark:text-emerald-300';
  return (
    <Badge
      variant="outline"
      className={`whitespace-nowrap font-mono tabular-nums ${tone}`}
    >
      {t('monitoring.execution.webhook.httpStatus', { status })}
    </Badge>
  );
}

function prettyBody(body: string): string {
  if (!/^\s*[[{]/.test(body)) return body;
  try {
    return JSON.stringify(JSON.parse(body), null, 2);
  } catch {
    return body;
  }
}

/**
 * The credential-free copy LangBot keeps of one public plugin webhook
 * request: request line, returned status, caller, allowlisted headers,
 * query parameter names and a text body preview.
 */
export default function WebhookRequestView({
  request,
  webhookName,
  responseStatus,
  durationMs,
  requestBytes,
  remoteAddr,
  userAgent,
}: {
  request: WebhookRequestPreview | null | undefined;
  webhookName?: string | null;
  responseStatus?: number | null;
  durationMs?: number | null;
  requestBytes?: number | null;
  remoteAddr?: string | null;
  userAgent?: string | null;
}) {
  const { t } = useTranslation();
  const preview = request ?? {};
  const headers = Object.entries(preview.headers ?? {});
  const query = Object.keys(preview.query ?? {});
  const size = requestBytes ?? preview.body_bytes ?? null;
  const facts: [string, React.ReactNode][] = [
    [
      t('monitoring.execution.webhook.responseStatus'),
      <HttpStatusBadge status={responseStatus ?? null} />,
    ],
    [
      t('monitoring.execution.webhook.duration'),
      durationMs != null ? formatRunDuration(durationMs) : '—',
    ],
    [t('monitoring.execution.webhook.size'), formatBytes(size)],
  ];
  const caller = [remoteAddr, userAgent].filter(Boolean).join(' · ');
  return (
    <div className="min-w-0 space-y-3 rounded-lg border bg-background p-3">
      <div className="flex min-w-0 items-center gap-2">
        <Badge variant="secondary" className="shrink-0 font-mono">
          {preview.method || 'POST'}
        </Badge>
        <code className="min-w-0 truncate font-mono text-sm">
          {webhookName ? `/${webhookName}` : ''}
          {preview.path || ''}
          {query.length > 0 ? `?${query.join('&')}` : ''}
        </code>
      </div>
      <div className="grid grid-cols-3 divide-x rounded-md border bg-muted/20">
        {facts.map(([label, value]) => (
          <div key={label} className="min-w-0 space-y-1 px-3 py-2">
            <p className="text-[11px] text-muted-foreground">{label}</p>
            <div className="text-sm font-semibold tabular-nums">{value}</div>
          </div>
        ))}
      </div>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-2 text-xs">
        {caller && (
          <>
            <dt className="text-muted-foreground">
              {t('monitoring.execution.webhook.caller')}
            </dt>
            <dd className="min-w-0 break-all font-mono">{caller}</dd>
          </>
        )}
        {headers.length > 0 && (
          <>
            <dt className="text-muted-foreground">
              {t('monitoring.execution.webhook.headers')}
            </dt>
            <dd className="min-w-0 space-y-0.5 font-mono">
              {headers.map(([name, value]) => (
                <div key={name} className="break-all">
                  <span className="text-muted-foreground">{name}:</span> {value}
                </div>
              ))}
            </dd>
          </>
        )}
        {query.length > 0 && (
          <>
            <dt className="text-muted-foreground">
              {t('monitoring.execution.webhook.query')}
            </dt>
            <dd className="flex min-w-0 flex-wrap items-center gap-1">
              {query.map((name) => (
                <Badge key={name} variant="outline" className="font-mono">
                  {name}
                </Badge>
              ))}
              <span className="text-muted-foreground">
                {t('monitoring.execution.webhook.queryMasked')}
              </span>
            </dd>
          </>
        )}
      </dl>
      <div className="space-y-1.5">
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <span className="font-medium text-foreground/80">
            {t('monitoring.execution.webhook.body')}
          </span>
          {preview.body_truncated && (
            <span>{t('monitoring.execution.webhook.bodyTruncated')}</span>
          )}
        </div>
        {preview.body ? (
          <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-md bg-muted/50 p-2 font-mono text-[11px] leading-4">
            {prettyBody(preview.body)}
          </pre>
        ) : (
          <p className="text-xs text-muted-foreground">
            {size
              ? t('monitoring.execution.webhook.bodyNotKept', {
                  size: formatBytes(size),
                })
              : t('monitoring.execution.webhook.noBody')}
          </p>
        )}
      </div>
      <p className="flex gap-1.5 text-[11px] text-muted-foreground">
        <ShieldCheck className="mt-0.5 size-3 shrink-0" aria-hidden="true" />
        <span>{t('monitoring.execution.webhook.redactionHint')}</span>
      </p>
    </div>
  );
}
