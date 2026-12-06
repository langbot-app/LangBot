import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, MessageSquare, RefreshCw } from 'lucide-react';
import { backendClient } from '@/app/infra/http';
import type {
  PluginWebhookDeliveries as Deliveries,
  PluginWebhookDelivery,
} from '@/app/infra/entities/plugin';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { Switch } from '@/components/ui/switch';
import { Label } from '@/components/ui/label';
import { formatRunDuration } from '@/app/home/agents/components/processor-run-timing';
import { formatDateTime } from '@/app/home/monitoring/utils/dateUtils';
import { HttpStatusBadge } from '@/app/home/monitoring/components/executions/WebhookRequestView';
import ExecutionDetailSheet, {
  type ExecutionSelection,
} from '@/app/home/monitoring/components/executions/ExecutionDetailSheet';

const PAGE = 10;

function DeliveryRow({
  delivery,
  onOpen,
}: {
  delivery: PluginWebhookDelivery;
  onOpen: () => void;
}) {
  const { t } = useTranslation();
  const failed = delivery.status === 'failed';
  return (
    <button
      type="button"
      onClick={onOpen}
      className="group flex w-full min-w-0 items-start gap-3 px-3 py-2.5 text-left transition-colors hover:bg-muted/50"
      data-testid="plugin-webhook-delivery"
    >
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex min-w-0 items-center gap-2">
          <HttpStatusBadge status={delivery.response_status} />
          <code className="min-w-0 truncate font-mono text-xs">
            <span className="text-muted-foreground">{delivery.method} </span>
            {`/${delivery.webhook_name ?? ''}${delivery.path ?? ''}`}
          </code>
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-muted-foreground">
          <span className="tabular-nums">
            {delivery.created_at_ms
              ? formatDateTime(new Date(delivery.created_at_ms))
              : '—'}
          </span>
          {delivery.duration_ms != null && (
            <span className="tabular-nums">
              {formatRunDuration(delivery.duration_ms)}
            </span>
          )}
          {delivery.sends.length > 0 && (
            <span className="inline-flex items-center gap-1">
              <MessageSquare className="size-3" aria-hidden="true" />
              {t('pluginWebhooks.sentCount', {
                count: delivery.sends.length,
              })}
            </span>
          )}
        </div>
        {failed && delivery.reason && (
          <p className="line-clamp-2 break-all text-xs text-destructive">
            {delivery.reason}
          </p>
        )}
      </div>
      <ChevronRight className="mt-1 size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
    </button>
  );
}

/**
 * Recent requests the plugin's webhooks received, newest first. Each one
 * opens the same execution trace as Monitoring, with the request preview and
 * the messages the plugin sent while handling it.
 */
export default function PluginWebhookDeliveries({
  pluginAuthor,
  pluginName,
  onStats,
}: {
  pluginAuthor: string;
  pluginName: string;
  onStats?: (stats: Deliveries['stats']) => void;
}) {
  const { t } = useTranslation();
  const [data, setData] = useState<Deliveries | null>(null);
  const [failedOnly, setFailedOnly] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const [selected, setSelected] = useState<ExecutionSelection | null>(null);

  const load = useCallback(
    async (offset = 0) => {
      setLoading(true);
      setError(false);
      try {
        const page = await backendClient.getPluginWebhookDeliveries(
          pluginAuthor,
          pluginName,
          {
            limit: PAGE,
            offset,
            ...(failedOnly ? { status: 'failed' as const } : {}),
          },
        );
        setData((previous) =>
          offset > 0 && previous
            ? { ...page, items: [...previous.items, ...page.items] }
            : page,
        );
        onStats?.(page.stats);
      } catch {
        setError(true);
      } finally {
        setLoading(false);
      }
    },
    [pluginAuthor, pluginName, failedOnly, onStats],
  );

  useEffect(() => {
    void load(0);
  }, [load]);

  return (
    <div className="space-y-2" data-testid="plugin-webhook-deliveries">
      <div className="flex items-center gap-2">
        <span className="text-sm font-medium">
          {t('pluginWebhooks.deliveries')}
        </span>
        {data && (
          <span className="text-xs tabular-nums text-muted-foreground">
            {data.total}
          </span>
        )}
        <div className="ml-auto flex items-center gap-3">
          <div className="flex items-center gap-1.5">
            <Switch
              id={`webhook-failed-only-${pluginAuthor}-${pluginName}`}
              checked={failedOnly}
              onCheckedChange={setFailedOnly}
            />
            <Label
              htmlFor={`webhook-failed-only-${pluginAuthor}-${pluginName}`}
              className="text-xs font-normal text-muted-foreground"
            >
              {t('pluginWebhooks.failedOnly')}
            </Label>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-7"
            disabled={loading}
            aria-label={t('pluginWebhooks.refresh')}
            title={t('pluginWebhooks.refresh')}
            onClick={() => void load(0)}
          >
            <RefreshCw
              className={`size-3.5 ${loading ? 'animate-spin' : ''}`}
            />
          </Button>
        </div>
      </div>
      {error && (
        <p className="text-sm text-destructive">
          {t('pluginWebhooks.deliveriesFailed')}
        </p>
      )}
      {!data && !error && <Skeleton className="h-16 w-full" />}
      {data && data.items.length === 0 && (
        <p className="rounded-lg border border-dashed px-3 py-4 text-center text-sm text-muted-foreground">
          {t('pluginWebhooks.noDeliveries')}
        </p>
      )}
      {data && data.items.length > 0 && (
        <div className="divide-y overflow-hidden rounded-lg border">
          {data.items.map((delivery) => (
            <DeliveryRow
              key={delivery.id}
              delivery={delivery}
              onOpen={() => setSelected({ source: 'event', id: delivery.id })}
            />
          ))}
        </div>
      )}
      {data?.has_more && (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={loading}
          onClick={() => void load(data.items.length)}
        >
          {t('pluginWebhooks.loadMore')}
        </Button>
      )}
      <ExecutionDetailSheet
        row={selected}
        onClose={() => setSelected(null)}
        onSelect={setSelected}
      />
    </div>
  );
}
