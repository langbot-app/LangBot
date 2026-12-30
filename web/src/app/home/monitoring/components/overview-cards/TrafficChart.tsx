import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { BarChart3, ChevronDown } from 'lucide-react';
import {
  AreaChart,
  Area,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
} from 'recharts';
import { Card } from '@/components/ui/card';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { Skeleton } from '@/components/ui/skeleton';
import { MonitoringData } from '../../types/monitoring';

import { uiLocale } from '@/i18n/locale';
interface TrafficChartProps {
  traffic?: MonitoringData['traffic'];
  loading?: boolean;
}

export default function TrafficChart(props: TrafficChartProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(() => {
    try {
      return localStorage.getItem('langbot-traffic-chart-open') !== 'false';
    } catch {
      return true;
    }
  });
  return (
    <Collapsible
      open={open}
      onOpenChange={(value) => {
        setOpen(value);
        try {
          localStorage.setItem('langbot-traffic-chart-open', String(value));
        } catch {
          /* Storage may be unavailable. */
        }
      }}
      asChild
    >
      <Card className="min-w-0 gap-0 overflow-hidden border py-0">
        <CollapsibleTrigger asChild>
          <button
            type="button"
            className="group flex w-full cursor-pointer flex-wrap items-center gap-2 px-4 py-4 @md/monitoring:px-5 text-left transition-colors hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
          >
            <span className="flex-1 text-base font-semibold">
              {t('monitoring.trafficChart.title')}
            </span>
            <span className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground @max-md/monitoring:order-last @max-md/monitoring:basis-full">
              <span className="flex items-center gap-1.5">
                <span className="h-1.5 w-4 rounded-full bg-(--lb-link)" />
                {t('monitoring.trafficChart.messages')}
              </span>
              <span className="flex items-center gap-1.5">
                <span className="h-1.5 w-4 rounded-full bg-(--lb-accent)" />
                {t('monitoring.trafficChart.llmCalls')}
              </span>
            </span>
            <ChevronDown
              className={`ml-2 size-4 text-muted-foreground transition-transform motion-reduce:transition-none ${open ? 'rotate-180' : ''}`}
            />
          </button>
        </CollapsibleTrigger>
        <CollapsibleContent>
          <div className="px-2 pb-4 @md/monitoring:px-4">
            <TrafficChartContent {...props} />
          </div>
        </CollapsibleContent>
      </Card>
    </Collapsible>
  );
}

function TrafficChartContent({ traffic, loading }: TrafficChartProps) {
  const { t, i18n } = useTranslation();
  const chartData = useMemo(
    () =>
      (traffic?.points ?? []).map((point) => ({
        ...point,
        time: point.timestamp.toLocaleString(
          uiLocale(),
          traffic?.bucket === 'day'
            ? { month: 'short', day: 'numeric' }
            : {
                month: 'short',
                day: 'numeric',
                hour: '2-digit',
                minute: '2-digit',
              },
        ),
      })),
    // Labels are formatted in the UI language, so recompute on a switch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [traffic, i18n.language],
  );

  if (loading && !traffic) {
    return (
      <div>
        <div className="h-44 @md/monitoring:h-[246px] flex items-center justify-center">
          <Skeleton className="w-full h-full rounded" />
        </div>
      </div>
    );
  }

  if (chartData.length === 0) {
    return (
      <div>
        <div className="h-44 @md/monitoring:h-[246px] flex flex-col items-center justify-center text-muted-foreground gap-2">
          <BarChart3 className="size-8" />
          <div className="text-sm">
            {t(
              traffic
                ? 'monitoring.trafficChart.noData'
                : 'monitoring.trafficChart.unavailable',
            )}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div>
      {traffic?.truncated && (
        <p role="status" className="text-sm text-muted-foreground mb-3">
          {t('monitoring.trafficChart.truncated')}
        </p>
      )}
      <div className="h-44 @md/monitoring:h-[246px]">
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart
            data={chartData}
            margin={{ top: 10, right: 20, left: 0, bottom: 0 }}
          >
            <defs>
              <linearGradient id="colorMessages" x1="0" y1="0" x2="0" y2="1">
                <stop
                  offset="5%"
                  stopColor="var(--lb-link)"
                  stopOpacity={0.2}
                />
                <stop
                  offset="95%"
                  stopColor="var(--lb-link)"
                  stopOpacity={0.01}
                />
              </linearGradient>
              <linearGradient id="colorLLMCalls" x1="0" y1="0" x2="0" y2="1">
                <stop
                  offset="5%"
                  stopColor="var(--lb-accent)"
                  stopOpacity={0.2}
                />
                <stop
                  offset="95%"
                  stopColor="var(--lb-accent)"
                  stopOpacity={0.01}
                />
              </linearGradient>
            </defs>
            <CartesianGrid
              strokeDasharray="4 4"
              stroke="var(--border)"
              vertical={false}
            />
            <XAxis
              dataKey="time"
              minTickGap={24}
              tick={{ fontSize: 12, fill: 'var(--muted-foreground)' }}
              tickLine={false}
              axisLine={false}
              dy={6}
            />
            <YAxis
              tick={{ fontSize: 12, fill: 'var(--muted-foreground)' }}
              tickLine={false}
              axisLine={false}
              width={40}
              allowDecimals={false}
            />
            <Tooltip
              contentStyle={{
                backgroundColor: 'var(--card)',
                border: '1px solid var(--border)',
                borderRadius: 'var(--lb-radius-card)',
                boxShadow: 'var(--lb-shadow-popup)',
                fontSize: '13px',
                padding: '12px',
                color: 'var(--foreground)',
              }}
              labelStyle={{
                fontWeight: 600,
                marginBottom: '8px',
                color: 'var(--foreground)',
              }}
              itemStyle={{ padding: '4px 0', color: 'var(--foreground)' }}
            />
            <Area
              isAnimationActive={false}
              type="monotone"
              dataKey="messages"
              name={t('monitoring.trafficChart.messages')}
              stroke="var(--lb-link)"
              strokeWidth={2}
              fillOpacity={1}
              fill="url(#colorMessages)"
              dot={false}
              activeDot={{ r: 6, strokeWidth: 2 }}
            />
            <Area
              isAnimationActive={false}
              type="monotone"
              dataKey="llmCalls"
              name={t('monitoring.trafficChart.llmCalls')}
              stroke="var(--lb-accent)"
              strokeDasharray="6 3"
              strokeWidth={2}
              fillOpacity={1}
              fill="url(#colorLLMCalls)"
              dot={false}
              activeDot={{ r: 6, strokeWidth: 2 }}
            />
          </AreaChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}
