import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';
import { ArrowDownRight, BellRing, Info } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';
import type { ExecutionSummary } from '@/app/infra/entities/api/monitoring-executions';
import { formatRunDuration } from '@/app/home/agents/components/processor-run-timing';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';

import { uiLocale } from '@/i18n/locale';
/**
 * Nudges admins toward alerts when the dashboard already shows failures but
 * the Workspace has not turned alerts on. Opens Settings → Alerts in place.
 */
function EnableAlertsHint({ failed }: { failed: number }) {
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();
  const currentWorkspace = useCurrentWorkspace();
  const canView = (currentWorkspace?.permissions ?? []).includes('audit.view');
  const settingsAction = searchParams.get('action');
  const [show, setShow] = useState(false);

  useEffect(() => {
    if (!canView || failed <= 0 || settingsAction) return;
    let active = true;
    backendClient
      .getAlertSummary()
      .then((summary) => {
        if (active) setShow(summary.enabled_instance_wide && !summary.enabled);
      })
      .catch(() => {
        if (active) setShow(false);
      });
    return () => {
      active = false;
    };
    // Re-check when the settings dialog closes (its ?action= is removed).
  }, [canView, failed, settingsAction]);

  if (!canView || failed <= 0 || !show) return null;
  return (
    <button
      type="button"
      onClick={() => {
        const params = new URLSearchParams(searchParams);
        params.set('action', 'showAlerts');
        setSearchParams(params);
      }}
      className="inline-flex w-fit items-center gap-1.5 rounded-md border border-red-500/25 bg-red-500/5 px-2 py-1 text-xs font-medium text-red-600 transition-colors hover:bg-red-500/10 dark:text-red-400"
    >
      <BellRing className="size-3.5" />
      {t('alerts.enableHint')}
    </button>
  );
}

function Help({ label, description }: { label: string; description: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          className="inline-grid size-6 shrink-0 cursor-help place-items-center rounded-full text-muted-foreground hover:bg-accent focus-visible:outline-2 focus-visible:outline-ring"
          aria-label={label}
        >
          <Info className="size-3.5" />
        </button>
      </TooltipTrigger>
      <TooltipContent className="max-w-[min(20rem,calc(100vw-2rem))] text-sm leading-6">
        {description}
      </TooltipContent>
    </Tooltip>
  );
}

interface ExecutionOverviewProps {
  summary: ExecutionSummary | null;
  loading: boolean;
  activeSessions?: number | null;
  scope?: string;
  onInspect: (target: 'failed' | 'tokens' | 'executions') => void;
}

export default function ExecutionOverviewCards({
  summary,
  loading,
  activeSessions,
  scope,
  onInspect,
}: ExecutionOverviewProps) {
  const { t } = useTranslation();
  const overview = summary?.executions;
  const usage = summary?.tokens;
  const number = (value?: number | null) =>
    value == null ? '—' : value.toLocaleString(uiLocale());
  const label = (name: string) => t('monitoring.execution.cards.' + name);
  const cards = [
    {
      name: 'totalExecutions',
      value: number(overview?.total),
      link: 'executions',
      hint: overview
        ? t('monitoring.execution.cards.bySource', {
            agent: number(overview.by_source.agent),
            pipeline: number(overview.by_source.pipeline),
          })
        : null,
    },
    {
      name: 'successRate',
      value: overview?.success_rate != null ? `${overview.success_rate}%` : '—',
      description: label('successRateHint'),
      hint: overview
        ? t('monitoring.execution.cards.denominator', {
            completed: number(overview.completed),
            denominator: number(overview.denominator),
          })
        : null,
    },
    {
      name: 'failed',
      value: number(overview?.failed),
      link: 'failed',
      hint: overview ? `${label('ignored')} ${number(overview.ignored)}` : null,
    },
    {
      name: 'tokens',
      value: number(usage?.total_tokens),
      link: 'tokens',
      description: label('tokensHint'),
      hint: usage
        ? t('monitoring.execution.cards.coverage', {
            withUsage: number(usage.calls_with_usage),
            calls: number(usage.calls),
          })
        : null,
    },
  ] as const;
  const latency = (ms: number | null | undefined) =>
    ms == null ? '—' : formatRunDuration(ms);
  return (
    <section
      data-testid="dashboard-metrics"
      aria-label={t('monitoring.overview')}
      className="min-w-0 rounded-(--lb-radius-card) bg-muted/80"
    >
      <div className="grid grid-cols-2 gap-y-4 py-4 @3xl/monitoring:grid-cols-4 @3xl/monitoring:py-5">
        {cards.map((card) => {
          const target = 'link' in card ? card.link : undefined;
          return (
            <div
              key={card.name}
              className="min-w-0 px-4 @3xl/monitoring:px-6 even:border-l @3xl/monitoring:[&:nth-child(3)]:border-l"
            >
              <div className="flex min-h-6 items-center gap-1 text-sm font-medium text-muted-foreground">
                {label(card.name)}
                {'description' in card && (
                  <Help
                    label={label(card.name)}
                    description={card.description}
                  />
                )}
              </div>
              {loading ? (
                <Skeleton className="my-2 h-8 w-2/3 bg-border" />
              ) : (
                <div
                  className={cn(
                    'my-1.5 text-[clamp(1.375rem,3cqi,2rem)] font-semibold leading-tight tracking-tight tabular-nums wrap-anywhere',
                    card.name === 'failed' &&
                      !!overview?.failed &&
                      'text-red-700 dark:text-red-400',
                  )}
                >
                  {target && summary ? (
                    <button
                      className="group inline-flex max-w-full cursor-pointer items-center gap-1 rounded text-left hover:text-(--lb-link) focus-visible:outline-2 focus-visible:outline-ring"
                      type="button"
                      data-testid={`metric-${target}`}
                      onClick={() => onInspect(target)}
                      aria-label={`${label(card.name)} ${card.value}`}
                    >
                      <span className="min-w-0">{card.value}</span>
                      <ArrowDownRight className="size-4 shrink-0 text-muted-foreground group-hover:text-(--lb-link)" />
                    </button>
                  ) : (
                    card.value
                  )}
                </div>
              )}
              <p className="text-xs leading-5 text-muted-foreground">
                {card.hint}
              </p>
              {card.name === 'totalExecutions' && !!overview?.debug && (
                <p className="text-xs leading-5 text-muted-foreground">
                  {t('monitoring.execution.cards.debugRuns', {
                    count: overview.debug,
                  })}
                </p>
              )}
              {card.name === 'failed' && !!overview?.failed && (
                <EnableAlertsHint failed={overview.failed} />
              )}
            </div>
          );
        })}
      </div>
      <div className="mx-4 flex flex-wrap items-center gap-x-5 gap-y-1 border-t py-3 text-xs text-muted-foreground tabular-nums @3xl/monitoring:mx-6">
        {[
          [t('monitoring.activeSessions'), activeSessions],
          [label('running'), overview?.running],
          [label('queued'), overview?.queued],
          [label('waiting'), overview?.waiting],
        ].map(([name, value]) => (
          <span key={name} className="inline-flex items-baseline gap-2">
            {name}
            <b className="text-sm font-medium text-foreground">
              {number(value as number)}
            </b>
          </span>
        ))}
        {overview && scope && !loading && overview.total > 0 && (
          <AssistantAction
            task="review"
            className="px-0 text-xs"
            reference={[
              scope,
              label('totalExecutions') + ' ' + number(overview.total),
              label('failed') + ' ' + number(overview.failed),
              label('successRate') +
                ' ' +
                (overview.success_rate == null
                  ? '—'
                  : overview.success_rate + '%'),
              label('tokens') + ' ' + number(usage?.total_tokens),
            ].join(' · ')}
          />
        )}
        <span className="inline-flex flex-wrap items-center gap-x-2 @3xl/monitoring:ml-auto">
          {label('latency')}
          <span>
            {label('p50')}{' '}
            <b className="font-medium text-foreground">
              {latency(overview?.p50_duration_ms)}
            </b>
          </span>
          <span>
            {label('p95')}{' '}
            <b className="font-medium text-foreground">
              {latency(overview?.p95_duration_ms)}
            </b>
          </span>
          <Help
            label={label('latency')}
            description={
              label('latencyHint') +
              ' ' +
              t('monitoring.execution.cards.sample', {
                count: overview?.duration_sample ?? 0,
              })
            }
          />
        </span>
      </div>
    </section>
  );
}
