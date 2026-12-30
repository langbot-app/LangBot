import React, { useEffect, useMemo, useState, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ComposedChart,
  Area,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
  Legend,
} from 'recharts';
import {
  Coins,
  ArrowDownToLine,
  ArrowUpFromLine,
  Gauge,
  AlertTriangle,
  TrendingUp,
} from 'lucide-react';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { Card } from '@/components/ui/card';
import { MetricCard } from './overview-cards/MetricCard';
import LoadErrorState from '@/components/LoadErrorState';
import { TabState } from './TabState';
import { httpClient } from '@/app/infra/http/HttpClient';
import { getErrorMessage } from '../utils';

import { uiLocale } from '@/i18n/locale';
interface TokenSummary {
  total_calls: number;
  success_calls: number;
  error_calls: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_tokens: number;
  total_cost: number;
  avg_tokens_per_call: number;
  avg_duration_ms: number;
  avg_tokens_per_second: number;
  zero_token_success_calls: number;
}

interface TokenByModel {
  model_name: string;
  calls: number;
  error_calls: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost: number;
  avg_tokens_per_call: number;
  avg_duration_ms: number;
}

interface TokenTimeseriesPoint {
  bucket: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  calls: number;
}

interface TokenStatistics {
  summary: TokenSummary;
  by_model: TokenByModel[];
  timeseries: TokenTimeseriesPoint[];
  bucket: string;
}

interface TokenMonitoringProps {
  mode?: 'all' | 'real' | 'debug';
  statusGroup?: string;
  botIds?: string[];
  pipelineIds?: string[];
  startTime?: string;
  endTime?: string;
  /** Bumped by the parent to trigger a refetch on manual refresh. */
  refreshKey?: number;
}

function formatNumber(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString(uiLocale());
}

const TOOLTIP_STYLE: React.CSSProperties = {
  backgroundColor: 'var(--card)',
  border: '1px solid var(--border)',
  borderRadius: '12px',
  boxShadow:
    '0 10px 15px -3px rgb(0 0 0 / 0.1), 0 4px 6px -4px rgb(0 0 0 / 0.1)',
  fontSize: '13px',
  padding: '12px',
  color: 'var(--foreground)',
};

export default function TokenMonitoring({
  mode,
  statusGroup,
  botIds,
  pipelineIds,
  startTime,
  endTime,
  refreshKey,
}: TokenMonitoringProps) {
  const { t } = useTranslation();
  const [bucket, setBucket] = useState<'hour' | 'day'>('hour');
  const [stats, setStats] = useState<TokenStatistics | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const botIdsKey = JSON.stringify(botIds);
  const pipelineIdsKey = JSON.stringify(pipelineIds);

  const fetchStats = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await httpClient.getTokenStatistics({
        mode,
        status:
          statusGroup && statusGroup !== 'all' ? [statusGroup] : undefined,
        botId: botIds,
        pipelineId: pipelineIds,
        startTime,
        endTime,
        bucket,
      });
      setStats(result);
    } catch (e) {
      setError(getErrorMessage(e));
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    mode,
    statusGroup,
    botIdsKey,
    pipelineIdsKey,
    startTime,
    endTime,
    bucket,
    refreshKey,
  ]);

  useEffect(() => {
    fetchStats();
  }, [fetchStats]);

  const chartData = useMemo(() => {
    if (!stats || !Array.isArray(stats.timeseries)) return [];
    return stats.timeseries.map((p) => ({
      bucket: p.bucket,
      input: p.input_tokens,
      output: p.output_tokens,
      total: p.total_tokens,
    }));
  }, [stats]);

  if (loading && !stats) {
    return <TabState loading rows={6} />;
  }

  if (error) {
    return (
      <LoadErrorState
        title={t('monitoring.loadError')}
        description={error}
        onRetry={fetchStats}
        busy={loading}
      />
    );
  }

  if (!stats || !stats.summary || stats.summary.total_calls === 0) {
    return (
      <TabState
        icon={<Coins className="h-12 w-12" />}
        title={t('monitoring.tokens.noData')}
      />
    );
  }

  const summary = stats.summary;
  const by_model = Array.isArray(stats.by_model) ? stats.by_model : [];

  const columns = [
    'calls',
    'inputTokens',
    'outputTokens',
    'totalTokens',
    'avgPerCall',
    'avgLatency',
  ] as const;
  return (
    <div className="space-y-6">
      {/* Data-quality warning: streamed calls that recorded 0 tokens */}
      {summary.zero_token_success_calls > 0 && (
        <div className="bg-amber-500/10 border border-amber-500/30 text-amber-700 dark:text-amber-400 rounded-xl p-4 text-sm flex items-start gap-2">
          <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
          <span>
            {t('monitoring.tokens.zeroTokenWarning', {
              count: summary.zero_token_success_calls,
            })}
          </span>
        </div>
      )}

      {/* Summary tiles */}
      <div className="grid min-w-0 grid-cols-2 gap-2 rounded-(--lb-radius-card) bg-muted/60 p-1 @lg/monitoring:grid-cols-3 @5xl/monitoring:grid-cols-6 [&>div]:min-w-0 [&>div]:wrap-anywhere @max-lg/monitoring:[&>div]:p-3">
        <MetricCard
          icon={<Coins className="h-4 w-4" />}
          label={t('monitoring.tokens.totalTokens')}
          value={formatNumber(summary.total_tokens)}
          hint={t('monitoring.tokens.acrossCalls', {
            count: summary.total_calls,
          })}
          accent="#3066ED"
        />
        <MetricCard
          icon={<ArrowDownToLine className="h-4 w-4" />}
          label={t('monitoring.tokens.inputTokens')}
          value={formatNumber(summary.total_input_tokens)}
          accent="#3066ED"
        />
        <MetricCard
          icon={<ArrowUpFromLine className="h-4 w-4" />}
          label={t('monitoring.tokens.outputTokens')}
          value={formatNumber(summary.total_output_tokens)}
          accent="#D97706"
        />
        <MetricCard
          icon={<TrendingUp className="h-4 w-4" />}
          label={t('monitoring.tokens.avgPerCall')}
          value={formatNumber(summary.avg_tokens_per_call)}
        />
        <MetricCard
          icon={<Gauge className="h-4 w-4" />}
          label={t('monitoring.tokens.throughput')}
          value={`${summary.avg_tokens_per_second}`}
          hint={t('monitoring.tokens.tokensPerSec')}
        />
        <MetricCard
          icon={<AlertTriangle className="h-4 w-4" />}
          label={t('monitoring.tokens.errorCalls')}
          value={`${summary.error_calls}`}
          hint={t('monitoring.tokens.ofTotal', { count: summary.total_calls })}
          accent="#ef4444"
        />
      </div>

      {/* Token usage over time */}
      <Card className="min-w-0 gap-3 p-3 @lg/monitoring:p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-base font-semibold text-foreground">
            {t('monitoring.tokens.usageOverTime')}
          </h3>
          <Tabs
            value={bucket}
            onValueChange={(value) => {
              if (value === 'hour' || value === 'day') setBucket(value);
            }}
          >
            <TabsList className="h-8">
              {(['hour', 'day'] as const).map((b) => (
                <TabsTrigger key={b} value={b} className="text-xs">
                  {t(`monitoring.tokens.bucket.${b}`)}
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
        </div>
        <div className="h-[320px]">
          <ResponsiveContainer width="100%" height="100%">
            <ComposedChart
              data={chartData}
              margin={{ top: 10, right: 20, left: 0, bottom: 0 }}
            >
              <defs>
                <linearGradient id="tokTotal" x1="0" y1="0" x2="0" y2="1">
                  <stop
                    offset="5%"
                    stopColor="var(--lb-link)"
                    stopOpacity={0.35}
                  />
                  <stop
                    offset="95%"
                    stopColor="var(--lb-link)"
                    stopOpacity={0.03}
                  />
                </linearGradient>
              </defs>
              <CartesianGrid
                strokeDasharray="3 3"
                stroke="var(--border)"
                vertical={false}
              />
              <XAxis
                dataKey="bucket"
                tick={{ fontSize: 12, fill: 'var(--muted-foreground)' }}
                tickLine={false}
                axisLine={{ stroke: 'var(--border)' }}
                dy={10}
              />
              <YAxis
                tick={{ fontSize: 12, fill: 'var(--muted-foreground)' }}
                tickLine={false}
                axisLine={{ stroke: 'var(--border)' }}
                width={48}
                tickFormatter={(v) => formatNumber(Number(v))}
              />
              <Tooltip
                contentStyle={TOOLTIP_STYLE}
                labelStyle={{
                  fontWeight: 600,
                  marginBottom: '8px',
                  color: 'var(--foreground)',
                }}
                formatter={(value: number) => formatNumber(Number(value))}
              />
              <Legend
                wrapperStyle={{
                  fontSize: '13px',
                  paddingTop: '16px',
                  fontWeight: 500,
                }}
                iconType="circle"
                iconSize={10}
              />
              <Bar
                isAnimationActive={false}
                dataKey="input"
                name={t('monitoring.tokens.inputTokens')}
                stackId="io"
                fill="#8DB4FF"
                radius={[0, 0, 0, 0]}
                barSize={18}
              />
              <Bar
                isAnimationActive={false}
                dataKey="output"
                name={t('monitoring.tokens.outputTokens')}
                stackId="io"
                fill="#F2A146"
                radius={[4, 4, 0, 0]}
                barSize={18}
              />
              <Area
                isAnimationActive={false}
                type="monotone"
                dataKey="total"
                name={t('monitoring.tokens.totalTokens')}
                stroke="var(--lb-link)"
                strokeWidth={2.5}
                fill="url(#tokTotal)"
                dot={false}
                activeDot={{ r: 5, strokeWidth: 2 }}
              />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
      </Card>

      {/* Per-model breakdown */}
      <Card className="min-w-0 gap-3 p-3 @lg/monitoring:p-5">
        <h3 className="text-base font-semibold text-foreground">
          {t('monitoring.tokens.byModel')}
        </h3>
        <Table>
          <TableHeader className="@max-3xl/monitoring:sr-only">
            <TableRow>
              <TableHead>{t('monitoring.tokens.model')}</TableHead>
              {columns.map((column) => (
                <TableHead key={column} className="text-right">
                  {t(`monitoring.tokens.${column}`)}
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {by_model.map((m) => {
              const values = {
                calls: (
                  <>
                    {m.calls}
                    {m.error_calls > 0 && (
                      <span className="text-destructive">
                        {' '}
                        ({m.error_calls}✕)
                      </span>
                    )}
                  </>
                ),
                inputTokens: formatNumber(m.input_tokens),
                outputTokens: formatNumber(m.output_tokens),
                totalTokens: <strong>{formatNumber(m.total_tokens)}</strong>,
                avgPerCall: formatNumber(m.avg_tokens_per_call),
                avgLatency: `${m.avg_duration_ms} ms`,
              };
              const share =
                summary.total_tokens > 0
                  ? (m.total_tokens / summary.total_tokens) * 100
                  : 0;
              return (
                <TableRow
                  key={m.model_name}
                  className="@max-3xl/monitoring:grid @max-3xl/monitoring:grid-cols-2 @max-3xl/monitoring:py-2"
                >
                  <TableCell className="col-span-2 max-w-60 whitespace-normal wrap-anywhere @max-3xl/monitoring:max-w-none">
                    <div className="font-medium text-foreground">
                      {m.model_name}
                    </div>
                    <div className="mt-1 h-1.5 w-full max-w-36 rounded-full bg-muted overflow-hidden">
                      <div
                        className="h-full rounded-full bg-primary"
                        style={{ width: `${share}%` }}
                      />
                    </div>
                  </TableCell>
                  {columns.map((column) => (
                    <TableCell
                      key={column}
                      className="text-right tabular-nums @max-3xl/monitoring:text-left @max-3xl/monitoring:whitespace-normal @max-3xl/monitoring:wrap-anywhere"
                    >
                      <span
                        aria-hidden="true"
                        className="mb-1 block text-xs text-muted-foreground @3xl/monitoring:hidden"
                      >
                        {t(`monitoring.tokens.${column}`)}
                      </span>
                      {values[column]}
                    </TableCell>
                  ))}
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Card>
    </div>
  );
}
