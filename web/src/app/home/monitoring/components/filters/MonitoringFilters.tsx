import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Checkbox } from '@/components/ui/checkbox';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { ChevronDown, ListFilter, RotateCcw, X } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { DateRange } from '../../types/monitoring';
import { Label } from '@/components/ui/label';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { TimeRangeOption } from '../../types/monitoring';
import type {
  ExecutionHandlingFilter,
  ExecutionModeFilter,
} from '@/app/infra/entities/api/monitoring-executions';

import { uiLocale } from '@/i18n/locale';
interface MonitoringFiltersProps {
  selectedBots: string[];
  selectedPipelines: string[];
  timeRange: TimeRangeOption;
  customDateRange?: DateRange | null;
  onCustomDateRangeChange?: (range: DateRange) => void;
  onBotsChange: (bots: string[]) => void;
  onPipelinesChange: (pipelines: string[]) => void;
  onTimeRangeChange: (timeRange: TimeRangeOption) => void;
  mode?: ExecutionModeFilter;
  onModeChange?: (value: ExecutionModeFilter) => void;
  statusGroup?: string;
  onStatusGroupChange?: (value: string) => void;
  handling?: ExecutionHandlingFilter;
  onHandlingChange?: (value: ExecutionHandlingFilter) => void;
  onReset: () => void;
}

const HANDLING_OPTIONS = ['ai', 'command', 'plugin', 'policy'] as const;

const HANDLING_COLORS: Record<string, string> = {
  ai: 'bg-emerald-500',
  command: 'bg-sky-500',
  plugin: 'bg-violet-500',
  policy: 'bg-amber-500',
};

const STATUS_GROUP_OPTIONS = [
  'completed',
  'failed',
  'running',
  'queued',
  'cancelled',
  'ignored',
];

const STATUS_COLORS: Record<string, string> = {
  completed: 'text-emerald-700 dark:text-emerald-400',
  failed: 'text-red-600 dark:text-red-400',
  running: 'text-blue-600 dark:text-blue-400',
  queued: 'text-amber-700 dark:text-amber-400',
  cancelled: 'text-slate-600 dark:text-slate-400',
  ignored: 'text-muted-foreground',
};

interface Bot {
  uuid: string;
  name: string;
  iconURL: string;
}

interface Processor {
  uuid: string;
  name: string;
  emoji?: string;
  kind: string;
}

export default function MonitoringFilters({
  selectedBots,
  selectedPipelines,
  timeRange,
  customDateRange,
  onCustomDateRangeChange,
  onBotsChange,
  onPipelinesChange,
  onTimeRangeChange,
  mode,
  onModeChange,
  statusGroup,
  onStatusGroupChange,
  handling,
  onHandlingChange,
  onReset,
}: MonitoringFiltersProps) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace()?.workspace.uuid;
  const [bots, setBots] = useState<Bot[]>([]);
  const [processors, setProcessors] = useState<Processor[]>([]);
  const [search, setSearch] = useState('');
  const query = search.trim().toLowerCase();
  const matchingProcessors = processors.filter((item) =>
    item.name?.toLowerCase().includes(query),
  );
  const [loadingBots, setLoadingBots] = useState(false);
  const [loadingProcessors, setLoadingProcessors] = useState(false);

  // Fetch bots list
  useEffect(() => {
    let active = true;
    setBots([]);
    const fetchBots = async () => {
      setLoadingBots(true);
      try {
        const response = await backendClient.getBots();
        // Filter out bots without uuid and map to local Bot interface
        const validBots = (response.bots || [])
          .filter((bot): bot is typeof bot & { uuid: string } => !!bot.uuid)
          .map((bot) => ({
            uuid: bot.uuid,
            name: bot.name,
            iconURL: backendClient.getAdapterIconURL(bot.adapter),
          }));
        if (active) setBots(validBots);
      } catch (error) {
        console.error('Failed to fetch bots:', error);
      } finally {
        if (active) setLoadingBots(false);
      }
    };

    fetchBots();
    return () => {
      active = false;
    };
  }, [workspace]);

  // Fetch all processor kinds from the same catalog as the sidebar
  useEffect(() => {
    let active = true;
    setProcessors([]);
    const fetchProcessors = async () => {
      setLoadingProcessors(true);
      try {
        const [response, workflows] = await Promise.all([
          backendClient.getAgents(),
          backendClient
            .getWorkflows()
            .then((result) => result.workflows || [])
            .catch(() => []),
        ]);
        // Preserve the custom icon displayed to the left of the sidebar name.
        const validProcessors = [
          ...(response.agents || []),
          ...workflows.map((workflow) => ({ ...workflow, kind: 'workflow' })),
        ]
          .filter(
            (pipeline): pipeline is typeof pipeline & { uuid: string } =>
              !!pipeline.uuid,
          )
          .map((pipeline) => ({
            uuid: pipeline.uuid,
            name: pipeline.name,
            emoji: pipeline.emoji ?? undefined,
            kind: pipeline.kind,
          }));
        if (active) setProcessors(validProcessors);
      } catch (error) {
        console.error('Failed to fetch processors:', error);
      } finally {
        if (active) setLoadingProcessors(false);
      }
    };

    fetchProcessors();
    return () => {
      active = false;
    };
  }, [workspace]);

  const handleBotChange = (value: string) => {
    if (value === 'all') {
      onBotsChange([]);
    } else {
      onBotsChange([value]);
    }
  };

  const customPending = useRef(false);
  const [dateOpen, setDateOpen] = useState(false);
  const [fromDate, setFromDate] = useState('');
  const [toDate, setToDate] = useState('');
  const localDate = (date: Date) =>
    new Date(date.getTime() - date.getTimezoneOffset() * 60000)
      .toISOString()
      .slice(0, 16);
  const openCustom = () => {
    setFromDate(
      localDate(customDateRange?.from ?? new Date(Date.now() - 86400000)),
    );
    setToDate(localDate(customDateRange?.to ?? new Date()));
    setDateOpen(true);
  };
  const from = new Date(fromDate);
  const to = new Date(toDate);
  const validDates =
    Number.isFinite(from.getTime()) &&
    Number.isFinite(to.getTime()) &&
    from < to &&
    to.getTime() - from.getTime() <= 365 * 86400000 &&
    to.getTime() <= Date.now();
  const handleTimeRangeChange = (value: string) => {
    if (value === 'custom') customPending.current = true;
    else onTimeRangeChange(value as TimeRangeOption);
  };
  const toggleProcessors = (ids: string[], checked: boolean) => {
    const next = new Set(selectedPipelines);
    ids.forEach((id) => (checked ? next.add(id) : next.delete(id)));
    onPipelinesChange([...next]);
  };
  const bot = bots.find((item) => item.uuid === selectedBots[0]);
  const active = [
    ...(selectedBots.length
      ? [
          {
            key: 'bot',
            label: bot?.name ?? t('monitoring.filters.bot'),
            clear: () => onBotsChange([]),
          },
        ]
      : []),
    ...(selectedPipelines.length
      ? [
          {
            key: 'processor',
            label:
              selectedPipelines.length === 1
                ? (processors.find((item) => item.uuid === selectedPipelines[0])
                    ?.name ?? t('monitoring.filters.processor'))
                : `${t('monitoring.filters.processor')} · ${selectedPipelines.length}`,
            clear: () => onPipelinesChange([]),
          },
        ]
      : []),
    ...(onModeChange && mode && mode !== 'all'
      ? [
          {
            key: 'mode',
            label: t(
              `monitoring.execution.filters.${mode === 'real' ? 'modeLive' : 'modeDebug'}`,
            ),
            clear: () => onModeChange('all'),
          },
        ]
      : []),
    ...(onStatusGroupChange && statusGroup && statusGroup !== 'all'
      ? [
          {
            key: 'status',
            label: t(`monitoring.execution.status.${statusGroup}`),
            clear: () => onStatusGroupChange('all'),
          },
        ]
      : []),
    ...(onHandlingChange && handling && handling !== 'all'
      ? [
          {
            key: 'handling',
            label: t(`monitoring.execution.handling.${handling}`),
            clear: () => onHandlingChange('all'),
          },
        ]
      : []),
  ];
  const changed = active.length > 0 || timeRange !== 'last24Hours';
  return (
    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2 @max-md/monitoring:flex-nowrap @max-xs/monitoring:gap-1">
      <Select
        value={timeRange === 'custom' ? '' : timeRange}
        onValueChange={handleTimeRangeChange}
      >
        <SelectTrigger
          id="monitoring-filter-time"
          aria-label={t('monitoring.filters.timeRange')}
          className="h-9 w-auto max-w-48 min-w-0 gap-2 @max-md/monitoring:max-w-36 @max-md/monitoring:px-2 @max-md/monitoring:gap-1 [&>svg]:shrink-0"
          title={
            timeRange === 'custom' && customDateRange
              ? `${customDateRange.from.toLocaleString(uiLocale())} – ${customDateRange.to.toLocaleString(uiLocale())}`
              : undefined
          }
        >
          {timeRange === 'custom' && customDateRange ? (
            <span className="min-w-0 truncate text-xs tabular-nums">
              {customDateRange.from.toLocaleDateString(uiLocale(), {
                month: '2-digit',
                day: '2-digit',
              })}
              {' – '}
              {customDateRange.to.toLocaleDateString(uiLocale(), {
                month: '2-digit',
                day: '2-digit',
              })}
            </span>
          ) : (
            <SelectValue />
          )}
        </SelectTrigger>
        <SelectContent
          onCloseAutoFocus={(event) => {
            if (customPending.current) {
              event.preventDefault();
              customPending.current = false;
              openCustom();
            }
          }}
        >
          <SelectItem value="lastHour">
            {t('monitoring.filters.lastHour')}
          </SelectItem>
          <SelectItem value="last6Hours">
            {t('monitoring.filters.last6Hours')}
          </SelectItem>
          <SelectItem value="last24Hours">
            {t('monitoring.filters.last24Hours')}
          </SelectItem>
          <SelectItem value="last7Days">
            {t('monitoring.filters.last7Days')}
          </SelectItem>
          {[30, 90, 180, 365].map((days) => (
            <SelectItem key={days} value={`last${days}Days`}>
              {t('monitoring.rangeDays', { days })}
            </SelectItem>
          ))}
          {onCustomDateRangeChange && (
            <SelectItem value="custom">
              {t('monitoring.customRange')}
            </SelectItem>
          )}{' '}
        </SelectContent>
      </Select>{' '}
      {onCustomDateRangeChange && (
        <>
          <Dialog open={dateOpen} onOpenChange={setDateOpen}>
            <DialogContent className="sm:max-w-md space-y-3">
              <DialogHeader>
                <DialogTitle>{t('monitoring.customRange')}</DialogTitle>
                <DialogDescription>
                  {t('monitoring.rangeHint')}
                </DialogDescription>
              </DialogHeader>
              <label className="block space-y-1 text-xs">
                {t('monitoring.rangeStart')}
                <Input
                  type="datetime-local"
                  value={fromDate}
                  max={toDate}
                  onChange={(event) => setFromDate(event.target.value)}
                />
              </label>
              <label className="block space-y-1 text-xs">
                {t('monitoring.rangeEnd')}
                <Input
                  type="datetime-local"
                  value={toDate}
                  min={fromDate}
                  max={localDate(new Date())}
                  onChange={(event) => setToDate(event.target.value)}
                />
              </label>

              <Button
                size="sm"
                className="w-full"
                disabled={!validDates}
                onClick={() => {
                  onCustomDateRangeChange({ from, to });
                  onTimeRangeChange('custom');
                  setDateOpen(false);
                }}
              >
                {t('common.confirm')}
              </Button>
            </DialogContent>
          </Dialog>
        </>
      )}
      <Popover>
        <PopoverTrigger asChild>
          <Button
            variant="outline"
            className="h-9 gap-2 px-3 font-normal @max-md/monitoring:gap-1 @max-md/monitoring:px-2.5"
            data-testid="monitoring-filters"
          >
            <ListFilter className="size-4" />
            <span className="@max-md/monitoring:sr-only">
              {t('monitoring.filters.title')}
            </span>
            {active.length > 0 && (
              <Badge className="h-5 min-w-5 px-1.5 tabular-nums">
                {active.length}
              </Badge>
            )}
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          collisionPadding={8}
          aria-label={t('monitoring.filters.title')}
          className="grid max-h-(--radix-popover-content-available-height) w-[min(20rem,calc(100vw-1rem))] gap-3 overflow-y-auto [scrollbar-gutter:auto]"
        >
          {/* Bot Filter */}
          <div className="min-w-0 space-y-1.5">
            <Label
              htmlFor="monitoring-filter-bot"
              className="text-xs font-medium text-muted-foreground"
            >
              {t('monitoring.filters.bot')}
            </Label>
            <Select
              value={selectedBots.length === 0 ? 'all' : selectedBots[0]}
              onValueChange={handleBotChange}
              disabled={loadingBots}
            >
              <SelectTrigger
                id="monitoring-filter-bot"
                className="h-9 w-full min-w-0"
              >
                <SelectValue
                  placeholder={
                    loadingBots
                      ? t('monitoring.filters.loading')
                      : t('monitoring.filters.selectBot')
                  }
                />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">
                  {t('monitoring.filters.allBots')}
                </SelectItem>
                {bots.map((bot) => (
                  <SelectItem key={bot.uuid} value={bot.uuid}>
                    <span className="flex min-w-0 items-center gap-2">
                      <img
                        src={bot.iconURL}
                        alt=""
                        className="size-4 shrink-0 rounded"
                      />
                      <span className="truncate">{bot.name}</span>
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          {/* Processor Filter */}
          <div className="min-w-0 space-y-1.5">
            <Label
              htmlFor="monitoring-filter-processor"
              className="text-xs font-medium text-muted-foreground"
            >
              {t('monitoring.filters.processor')}
            </Label>
            <Popover
              onOpenChange={(open) => {
                if (!open) setSearch('');
              }}
            >
              <PopoverTrigger asChild>
                <Button
                  id="monitoring-filter-processor"
                  variant="outline"
                  disabled={loadingProcessors}
                  className="h-9 w-full justify-between bg-muted font-normal"
                >
                  <span className="truncate">
                    {selectedPipelines.length
                      ? t('agents.apiToolsSelected', {
                          count: selectedPipelines.length,
                        })
                      : t('monitoring.filters.allProcessors')}
                  </span>
                  <ChevronDown className="ml-2 size-4 shrink-0 text-muted-foreground" />
                </Button>
              </PopoverTrigger>
              <PopoverContent
                align="start"
                aria-label={t('monitoring.filters.processor')}
                collisionPadding={8}
                className="flex max-h-[min(24rem,var(--radix-popover-content-available-height))] w-[min(20rem,calc(100vw-1rem))] flex-col gap-1 p-2"
              >
                {processors.length > 5 && (
                  <Input
                    type="search"
                    aria-label={t('common.search')}
                    placeholder={t('common.search')}
                    className="h-9 shrink-0"
                    value={search}
                    onChange={(event) => setSearch(event.target.value)}
                  />
                )}
                <div className="min-h-0 overflow-y-auto">
                  {query && !matchingProcessors.length && (
                    <p
                      role="status"
                      className="py-6 text-center text-sm text-muted-foreground"
                    >
                      {t('sidebar.searchEmpty')}
                    </p>
                  )}
                  {!query && (
                    <Button
                      variant="ghost"
                      size="sm"
                      className="mb-1 w-full justify-start"
                      onClick={() => onPipelinesChange([])}
                    >
                      {t('monitoring.filters.allProcessors')}
                    </Button>
                  )}
                  {['pipeline', 'agent', 'workflow', 'event_processor'].map(
                    (kind) => {
                      const group = matchingProcessors.filter(
                        (item) => item.kind === kind,
                      );
                      if (!group.length) return null;
                      const selected = group.filter((item) =>
                        selectedPipelines.includes(item.uuid),
                      ).length;
                      return (
                        <div key={kind} className="py-2">
                          <label className="mb-1 flex cursor-pointer items-center gap-2 rounded px-2 py-1.5 text-xs font-medium text-muted-foreground hover:bg-muted">
                            <Checkbox
                              checked={
                                selected === group.length
                                  ? true
                                  : selected
                                    ? 'indeterminate'
                                    : false
                              }
                              onCheckedChange={(checked) =>
                                toggleProcessors(
                                  group.map((item) => item.uuid),
                                  checked === true,
                                )
                              }
                            />
                            <span className="flex-1">
                              {t(
                                `monitoring.execution.kind.${kind === 'event_processor' ? 'processor' : kind}`,
                              )}
                            </span>
                            <span>{t('agents.apiToolsSelectAll')}</span>
                          </label>
                          {group.map((item) => (
                            <label
                              key={item.uuid}
                              className="flex cursor-pointer items-center gap-2 rounded px-2 py-2 text-sm hover:bg-muted"
                            >
                              <Checkbox
                                checked={selectedPipelines.includes(item.uuid)}
                                onCheckedChange={(checked) =>
                                  toggleProcessors(
                                    [item.uuid],
                                    checked === true,
                                  )
                                }
                              />
                              <span aria-hidden="true">{item.emoji}</span>
                              <span className="truncate">{item.name}</span>
                            </label>
                          ))}
                        </div>
                      );
                    },
                  )}
                </div>
              </PopoverContent>
            </Popover>
          </div>

          {/* Mode Filter */}
          {onModeChange && (
            <div className="min-w-0 space-y-1.5">
              <Label
                htmlFor="monitoring-filter-mode"
                className="text-xs font-medium text-muted-foreground"
              >
                {t('monitoring.execution.filters.mode')}
              </Label>
              <Select
                value={mode ?? 'all'}
                onValueChange={(value) =>
                  onModeChange(value as ExecutionModeFilter)
                }
              >
                <SelectTrigger
                  id="monitoring-filter-mode"
                  className="h-9 w-full min-w-0"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">
                    {t('monitoring.execution.filters.modeAll')}
                  </SelectItem>
                  <SelectItem value="real">
                    {t('monitoring.execution.filters.modeLive')}
                  </SelectItem>
                  <SelectItem value="debug">
                    {t('monitoring.execution.filters.modeDebug')}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
          )}

          {/* Status Filter */}
          {onStatusGroupChange && (
            <div className="min-w-0 space-y-1.5">
              <Label
                htmlFor="monitoring-filter-status"
                className="text-xs font-medium text-muted-foreground"
              >
                {t('monitoring.execution.filters.status')}
              </Label>
              <Select
                value={statusGroup ?? 'all'}
                onValueChange={(value) => onStatusGroupChange(value)}
              >
                <SelectTrigger
                  id="monitoring-filter-status"
                  className="h-9 w-full min-w-0"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">
                    {t('monitoring.execution.filters.statusAll')}
                  </SelectItem>
                  {STATUS_GROUP_OPTIONS.map((group) => (
                    <SelectItem key={group} value={group}>
                      <span
                        className={`flex items-center gap-2 ${STATUS_COLORS[group]}`}
                      >
                        <span
                          aria-hidden="true"
                          className="size-2 shrink-0 rounded-full bg-current"
                        />
                        {t(`monitoring.execution.status.${group}`)}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}

          {/* Handling Filter */}
          {onHandlingChange && (
            <div className="min-w-0 space-y-1.5">
              <Label
                htmlFor="monitoring-filter-handling"
                className="text-xs font-medium text-muted-foreground"
              >
                {t('monitoring.execution.filters.handling')}
              </Label>
              <Select
                value={handling ?? 'all'}
                onValueChange={(value) =>
                  onHandlingChange(value as ExecutionHandlingFilter)
                }
              >
                <SelectTrigger
                  id="monitoring-filter-handling"
                  className="h-9 w-full min-w-0"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">
                    {t('monitoring.execution.filters.handlingAll')}
                  </SelectItem>
                  {HANDLING_OPTIONS.map((value) => (
                    <SelectItem key={value} value={value}>
                      <span className="flex items-center gap-2">
                        <span
                          aria-hidden="true"
                          className={`size-2 shrink-0 rounded-full ${HANDLING_COLORS[value]}`}
                        />
                        {t(`monitoring.execution.handling.${value}`)}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}
          {changed && (
            <Button
              variant="outline"
              size="sm"
              className="sm:hidden"
              onClick={onReset}
            >
              <RotateCcw className="size-4" />
              {t('monitoring.filters.reset')}
            </Button>
          )}
        </PopoverContent>
      </Popover>
      {active.map((item) => (
        <Badge
          key={item.key}
          variant="secondary"
          className="h-7 max-w-40 gap-1 pr-1 font-normal @max-md/monitoring:hidden"
        >
          <span className="truncate">{item.label}</span>
          <Button
            variant="ghost"
            size="icon"
            className="size-5 rounded-full"
            aria-label={t('monitoring.filters.remove', { name: item.label })}
            onClick={item.clear}
          >
            <X className="size-3" />
          </Button>
        </Badge>
      ))}
      {changed && (
        <Button
          variant="ghost"
          size="sm"
          className="h-9 px-2 text-muted-foreground max-sm:hidden"
          aria-label={t('monitoring.filters.reset')}
          title={t('monitoring.filters.reset')}
          onClick={onReset}
        >
          <RotateCcw className="size-4" />
          <span className="@max-3xl/monitoring:hidden">
            {t('monitoring.filters.reset')}
          </span>
        </Button>
      )}
    </div>
  );
}
