import React, {
  Suspense,
  useState,
  useEffect,
  useMemo,
  useCallback,
  useRef,
} from 'react';
import { useSearchParams } from 'react-router-dom';
import { Input } from '@/components/ui/input';
import { useTranslation } from 'react-i18next';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Button } from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from '@/components/ui/select';
import LoadErrorState from '@/components/LoadErrorState';
import { Card } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import {
  ChevronRight,
  ChevronDown,
  ExternalLink,
  RefreshCw,
  Sparkles,
  CheckCircle2,
  Activity,
  Search,
  Maximize2,
  Minimize2,
} from 'lucide-react';
import { TabState } from './components/TabState';
import { BotActivity } from './components/overview-cards/BotActivity';
import SystemStatusCard from './components/overview-cards/SystemStatusCards';
import TrafficChart from './components/overview-cards/TrafficChart';
import MonitoringFilters from './components/filters/MonitoringFilters';
import TokenMonitoring from './components/TokenMonitoring';
import { ExportDropdown } from './components/ExportDropdown';
import { useMonitoringFilters } from './hooks/useMonitoringFilters';
import { useMonitoringData } from './hooks/useMonitoringData';
import { useFeedbackData } from './hooks/useFeedbackData';
import { FeedbackStatsCards } from './components/FeedbackCard';
import { FeedbackList } from './components/FeedbackList';
import ExecutionOverviewCards from './components/overview-cards/ExecutionOverviewCards';
import ExecutionTable from './components/executions/ExecutionTable';
import ExecutionDetailSheet, {
  type ExecutionSelection,
} from './components/executions/ExecutionDetailSheet';
import { useExecutions } from './hooks/useExecutions';
import { cn } from '@/lib/utils';
import { resolveMonitoringWindow } from './utils/dateUtils';
import { LoadingPage } from '@/components/ui/loading-spinner';
import { useCurrentWorkspace } from '@/app/infra/http';

import { uiLocale } from '@/i18n/locale';

const recordTabs = [
  ['executions', 'monitoring.execution.tabs.executions'],
  ['modelCalls', 'monitoring.tabs.modelCalls'],
  ['tokens', 'monitoring.tabs.tokens'],
  ['feedback', 'monitoring.tabs.feedback'],
  ['errors', 'monitoring.tabs.errors'],
] as const;

function MonitoringPageContent() {
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const [searchParams, setSearchParams] = useSearchParams();
  const focused = searchParams.get('view') === 'records';
  const [find, setFind] = useState('');
  const listRef = useRef<HTMLDivElement>(null);
  // Only the current page is available locally. Date, status and resource
  // filters continue to apply to the entire server-side result set.
  const query = find.trim().toLocaleLowerCase(uiLocale());
  function toggleView() {
    const next = new URLSearchParams(searchParams);
    if (focused) next.delete('view');
    else next.set('view', 'records');
    setSearchParams(next);
    listRef.current?.scrollTo({ top: 0 });
  }
  const canExport =
    currentWorkspace?.permissions.includes('data.export') ?? false;
  const {
    filterState,
    setSelectedBots,
    setSelectedPipelines,
    setTimeRange,
    setCustomDateRange,
    setExecutionMode,
    setExecutionStatus,
    setExecutionHandling,
    resetFilters,
  } = useMonitoringFilters();
  const executionHandling = filterState.handling ?? 'all';
  const executionMode = filterState.mode ?? 'all';
  const executionStatus = filterState.statusGroup ?? 'all';
  const {
    data,
    loading: monitoringRefreshing,
    error,
    refetch,
  } = useMonitoringData({
    ...filterState,
    mode: executionMode,
    statusGroup: executionStatus,
  });
  const [executionOffset, setExecutionOffset] = useState(0);
  const [selectedExecution, setSelectedExecution] =
    useState<ExecutionSelection | null>(null);
  const EXECUTIONS_PAGE_SIZE = 50;

  const {
    result: executionResult,
    windowUsed,
    loading: executionRefreshing,
    error: executionError,
    refetch: refetchExecutions,
  } = useExecutions({
    selectedBots: filterState.selectedBots,
    selectedPipelines: filterState.selectedPipelines,
    selectedAgents: [],
    source: 'all',
    mode: executionMode,
    handling: executionHandling,
    statusGroup: executionStatus,
    timeRange: filterState.timeRange,
    customDateRange: filterState.customDateRange,
    limit: EXECUTIONS_PAGE_SIZE,
    offset: executionOffset,
  });

  const pageRows = executionResult?.items ?? [];
  const visibleRows =
    query && focused
      ? pageRows.filter((row) =>
          [
            row.id,
            row.target_name,
            row.target_id,
            row.bot_name,
            row.title,
            row.input_preview,
            row.user_name,
            row.user_id,
            row.runner_id,
            row.command_name,
          ].some((value) =>
            value?.toLocaleLowerCase(uiLocale()).includes(query),
          ),
        )
      : pageRows;

  // Reset paging whenever the execution filters narrow the result set.
  useEffect(() => {
    setExecutionOffset(0);
    setFind('');
  }, [
    executionMode,
    executionHandling,
    executionStatus,
    filterState.selectedBots,
    filterState.selectedPipelines,
    filterState.timeRange,
    filterState.customDateRange,
  ]);

  useEffect(() => {
    setFind('');
  }, [executionOffset, focused]);

  // Counter to force feedbackTimeRange recomputation on manual refresh
  const [feedbackRefreshKey, setFeedbackRefreshKey] = useState(0);

  // Get time range for feedback data
  const feedbackTimeRange = useMemo(
    () =>
      resolveMonitoringWindow(
        filterState.timeRange,
        filterState.customDateRange,
      ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [filterState.timeRange, filterState.customDateRange, feedbackRefreshKey],
  );

  // Feedback data hook
  const {
    feedback: feedbackList,
    stats: feedbackStats,
    loading: feedbackRefreshing,
  } = useFeedbackData({
    mode: executionMode,
    statusGroup: executionStatus,
    botIds:
      filterState.selectedBots.length > 0
        ? filterState.selectedBots
        : undefined,
    pipelineIds:
      filterState.selectedPipelines.length > 0
        ? filterState.selectedPipelines
        : undefined,
    startTime: feedbackTimeRange.startTime,
    endTime: feedbackTimeRange.endTime,
    limit: 50,
  });

  const loading = monitoringRefreshing && !data;
  const executionLoading = executionRefreshing && !executionResult;
  const feedbackLoading = feedbackRefreshing && !feedbackStats;
  const refreshing =
    monitoringRefreshing || executionRefreshing || feedbackRefreshing;
  const countdown = useRef(0);
  const intervalRef = useRef(0);
  const [remainingSeconds, setRemainingSeconds] = useState(0);
  // Combined refresh handler for both monitoring and feedback data
  const handleRefresh = useCallback(() => {
    countdown.current = intervalRef.current;
    setRemainingSeconds(countdown.current);
    refetch();
    refetchExecutions();
    setFeedbackRefreshKey((k) => k + 1);
  }, [refetch, refetchExecutions]);

  const [refreshInterval, setRefreshInterval] = useState(() => {
    try {
      const saved = Number(
        localStorage.getItem('langbot-dashboard-refresh-interval'),
      );
      return [5, 15, 30, 60, 300].includes(saved) ? saved : 0;
    } catch {
      return 0;
    }
  });
  const refreshState = useRef({ handleRefresh, busy: false });
  useEffect(() => {
    refreshState.current = { handleRefresh, busy: refreshing };
  }, [handleRefresh, refreshing]);
  useEffect(() => {
    intervalRef.current = refreshInterval;
    countdown.current = refreshInterval;
    setRemainingSeconds(refreshInterval);
    if (!refreshInterval || error) return;
    const timer = window.setInterval(() => {
      if (
        document.visibilityState === 'visible' &&
        !refreshState.current.busy
      ) {
        countdown.current = Math.max(0, countdown.current - 1);
        setRemainingSeconds(countdown.current);
        if (countdown.current === 0) {
          refreshState.current.busy = true;
          refreshState.current.handleRefresh();
        }
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [refreshInterval, error]);

  // State for expanded errors
  const [expandedErrorId, setExpandedErrorId] = useState<string | null>(null);

  // State for controlled tabs
  const [activeTab, setActiveTab] = useState<string>('executions');

  const records = useRef<HTMLDivElement>(null);
  function inspect(target: 'executions' | 'failed' | 'tokens') {
    if (target === 'failed') setExecutionStatus('failed');
    setActiveTab(target === 'tokens' ? 'tokens' : 'executions');
    window.requestAnimationFrame(() => {
      records.current?.focus({ preventScroll: true });
      records.current?.scrollIntoView({ block: 'start' });
    });
  }

  // Resolve the owning record server-side, including records outside this page.
  const jumpToMessage = (identifier: string) => {
    setActiveTab('executions');
    setSelectedExecution({ source: 'auto', id: identifier });
  };

  const toggleErrorExpand = (errorId: string) => {
    if (expandedErrorId === errorId) {
      setExpandedErrorId(null);
    } else {
      setExpandedErrorId(errorId);
    }
  };

  return (
    <div
      ref={listRef}
      className={cn(
        '@container/monitoring mx-auto h-full w-full max-w-[1520px] overflow-x-hidden overflow-y-auto overscroll-contain',
        focused && 'flex flex-col',
      )}
    >
      {/* One row: what is shown comes first, how to narrow it down stays small. */}
      {!error && (
        <div className="sticky top-0 z-10 flex shrink-0 flex-wrap items-center gap-2 bg-background pb-4 @3xl/monitoring:px-3 @3xl/monitoring:pt-4">
          <h1 className="mr-4 text-[28px] font-semibold tracking-tight @max-3xl/monitoring:sr-only">
            {t(focused ? 'indexUx.runs' : 'monitoring.title')}
          </h1>
          <MonitoringFilters
            selectedBots={filterState.selectedBots}
            selectedPipelines={filterState.selectedPipelines}
            timeRange={filterState.timeRange}
            onBotsChange={setSelectedBots}
            onPipelinesChange={setSelectedPipelines}
            onTimeRangeChange={setTimeRange}
            customDateRange={filterState.customDateRange}
            onCustomDateRangeChange={setCustomDateRange}
            mode={executionMode}
            onModeChange={setExecutionMode}
            statusGroup={executionStatus}
            onStatusGroupChange={setExecutionStatus}
            handling={executionHandling}
            onHandlingChange={setExecutionHandling}
            onReset={resetFilters}
          />
          <div className="ml-auto flex shrink-0 items-center gap-2 [&_button]:h-9">
            {canExport && <ExportDropdown filterState={filterState} />}
            <div className="relative flex items-center overflow-hidden rounded-(--lb-radius-button) border border-input bg-card">
              <Button
                variant="ghost"
                size="sm"
                onClick={handleRefresh}
                disabled={refreshing}
                aria-label={t('monitoring.refreshData')}
                className="gap-2 rounded-none px-3"
              >
                <RefreshCw
                  className={cn('size-3.5', refreshing && 'animate-spin')}
                />
                <span className="@max-3xl/monitoring:hidden">
                  {t('monitoring.refreshData')}
                </span>
                {refreshInterval > 0 && (
                  <span className="min-w-8 text-right text-xs tabular-nums text-muted-foreground">
                    {remainingSeconds}s
                  </span>
                )}
              </Button>
              <Select
                value={String(refreshInterval)}
                onValueChange={(value) => {
                  setRefreshInterval(Number(value));
                  try {
                    localStorage.setItem(
                      'langbot-dashboard-refresh-interval',
                      value,
                    );
                  } catch {
                    /* Storage may be unavailable. */
                  }
                }}
              >
                <SelectTrigger
                  className="w-11 justify-center rounded-l-none border-0 border-l border-input bg-transparent px-2 shadow-none [&>svg:last-child]:hidden"
                  aria-label={t('monitoring.autoRefreshLabel')}
                  title={
                    refreshInterval
                      ? t('monitoring.autoRefreshEvery', {
                          seconds: refreshInterval,
                        })
                      : t('monitoring.autoRefreshOff')
                  }
                >
                  <span aria-hidden="true">
                    <ChevronDown className="size-3.5" />
                  </span>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="0">
                    {t('monitoring.autoRefreshOff')}
                  </SelectItem>
                  {[5, 15, 30, 60, 300].map((seconds) => (
                    <SelectItem key={seconds} value={String(seconds)}>
                      {t('monitoring.autoRefreshEvery', { seconds })}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {refreshInterval > 0 && (
                <div
                  className="pointer-events-none absolute inset-x-0 bottom-0 h-0.5 bg-primary/10"
                  aria-hidden="true"
                >
                  <div
                    className="h-full origin-left bg-primary/70 transition-transform duration-700 ease-linear motion-reduce:transition-none"
                    style={{
                      transform: `scaleX(${remainingSeconds / refreshInterval})`,
                    }}
                  />
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Content Area */}
      {error ? (
        <LoadErrorState
          title={t('monitoring.loadError')}
          onRetry={handleRefresh}
          busy={refreshing}
        />
      ) : (
        <div
          className={cn(
            'relative z-0 flex flex-col gap-4 pb-4 @3xl/monitoring:px-3',
            focused && 'min-h-[26rem] flex-1',
          )}
        >
          {!focused && (
            <>
              <ExecutionOverviewCards
                summary={executionResult?.summary ?? null}
                loading={executionLoading}
                activeSessions={data?.overview?.activeSessions ?? null}
                onInspect={inspect}
                scope={
                  windowUsed &&
                  [
                    windowUsed.startTime + ' – ' + windowUsed.endTime,
                    ...[
                      ...filterState.selectedBots,
                      ...filterState.selectedPipelines,
                    ].filter((id) => /^[0-9a-z_-]{1,64}$/i.test(id)),
                    ...[
                      executionMode,
                      executionStatus,
                      executionHandling,
                    ].filter((value) => value !== 'all'),
                  ].join(' · ')
                }
              />

              <div className="grid min-w-0 items-start gap-4 @4xl/monitoring:grid-cols-[minmax(0,1fr)_minmax(17rem,28%)]">
                <TrafficChart traffic={data?.traffic} loading={loading} />
                <aside className="grid min-w-0 gap-3 @lg/monitoring:grid-cols-2 @4xl/monitoring:flex @4xl/monitoring:flex-col @4xl/monitoring:gap-2 @4xl/monitoring:rounded-(--lb-radius-card) @4xl/monitoring:bg-muted/60">
                  <div className="min-w-0 rounded-(--lb-radius-card) bg-muted/60 @4xl/monitoring:bg-transparent">
                    <BotActivity
                      selected={filterState.selectedBots}
                      onChange={setSelectedBots}
                    />
                  </div>
                  <SystemStatusCard refreshKey={feedbackRefreshKey} />
                </aside>
              </div>
            </>
          )}
          {/* Tabs Section */}
          {!loading && data && (
            <div
              className="space-y-1 text-sm text-muted-foreground empty:hidden"
              role="status"
            >
              {activeTab === 'modelCalls' &&
                data.totalCount.llmCalls + data.totalCount.embeddingCalls >
                  data.modelCalls.length && (
                  <p>
                    {t('monitoring.partialModelCalls', {
                      shown: data.modelCalls.length,
                      total:
                        data.totalCount.llmCalls +
                        data.totalCount.embeddingCalls,
                    })}
                  </p>
                )}
              {(data.totalCount.toolCalls ?? 0) > data.toolCalls.length && (
                <p>
                  {t('monitoring.partialToolCalls', {
                    shown: data.toolCalls.length,
                    total: data.totalCount.toolCalls,
                  })}
                </p>
              )}
              {activeTab === 'errors' &&
                data.totalCount.errors > data.errors.length && (
                  <p>
                    {t('monitoring.partialErrors', {
                      shown: data.errors.length,
                      total: data.totalCount.errors,
                    })}
                  </p>
                )}
            </div>
          )}
          {/* Detail records region: one fixed-height surface for every tab. Tab
              switches and expanded records scroll inside it, so the page never
              resizes and nothing below the fold is pushed out of view. */}
          <div
            ref={records}
            tabIndex={-1}
            data-testid="dashboard-records"
            className={cn(
              'flex min-h-[24rem] scroll-mt-24 flex-col overflow-hidden rounded-(--lb-radius-card) bg-background outline-none',
              focused ? 'flex-1' : 'h-[min(72vh,48rem)] border',
            )}
          >
            <Tabs
              value={activeTab}
              onValueChange={setActiveTab}
              className="flex h-full min-h-0 w-full flex-col gap-0"
            >
              <div className="flex min-w-0 items-center justify-between gap-2 px-3 pt-4 pb-1 @3xl/monitoring:px-5">
                <TabsList
                  aria-label={t('indexUx.runs')}
                  className="h-auto min-w-0 max-w-full flex-wrap justify-start gap-0.5"
                >
                  {recordTabs.map(([key, title]) => (
                    <TabsTrigger
                      key={key}
                      value={key}
                      className="h-auto min-h-8 min-w-0 flex-auto px-2 py-1.5 @max-lg/monitoring:basis-[30%] text-xs whitespace-normal wrap-anywhere @lg/monitoring:px-3 @lg/monitoring:text-sm @3xl/monitoring:px-4"
                    >
                      {t(title)}
                    </TabsTrigger>
                  ))}
                </TabsList>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={toggleView}
                  aria-label={t(
                    focused ? 'monitoring.title' : 'indexUx.viewRuns',
                  )}
                  title={t(focused ? 'monitoring.title' : 'indexUx.viewRuns')}
                >
                  {focused ? <Minimize2 /> : <Maximize2 />}
                  <span className="@max-4xl/monitoring:hidden">
                    {t(focused ? 'monitoring.title' : 'indexUx.viewRuns')}
                  </span>
                </Button>
              </div>

              <TabsContent
                value="executions"
                className="m-0 flex min-h-0 flex-1 flex-col"
              >
                {focused && (
                  <div className="mt-3 flex flex-wrap items-center justify-between gap-2 px-3 @3xl/monitoring:px-5">
                    <div
                      className="flex flex-wrap items-center gap-1"
                      role="group"
                      aria-label={t('monitoring.execution.filters.status')}
                    >
                      {['all', 'failed', 'running', 'completed'].map(
                        (status) => (
                          <button
                            key={status}
                            type="button"
                            aria-pressed={executionStatus === status}
                            className="min-h-8 cursor-pointer rounded-xl px-2.5 text-sm text-muted-foreground hover:bg-muted focus-visible:outline-ring aria-pressed:bg-(--lb-selection) aria-pressed:text-(--lb-link)"
                            onClick={() => setExecutionStatus(status)}
                          >
                            {t(
                              status === 'all'
                                ? 'indexUx.all'
                                : 'monitoring.execution.status.' + status,
                            )}
                          </button>
                        ),
                      )}
                    </div>
                    <div className="relative w-full @lg/monitoring:w-60">
                      <Search
                        aria-hidden
                        className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground"
                      />
                      <Input
                        type="search"
                        className="pl-9"
                        value={find}
                        onChange={(event) => setFind(event.target.value)}
                        aria-label={t('indexUx.searchPage')}
                        placeholder={t('indexUx.searchPage')}
                      />
                    </div>
                  </div>
                )}

                {executionError ? (
                  <div className="px-3 pt-4 sm:px-6">
                    <LoadErrorState
                      title={t('monitoring.execution.detail.loadError')}
                      onRetry={handleRefresh}
                      busy={refreshing}
                    />
                  </div>
                ) : (
                  <>
                    <div className="min-h-0 flex-1 overflow-hidden px-3 pt-3 pb-4 @3xl/monitoring:px-5">
                      {executionLoading ? (
                        <TabState loading rows={6} />
                      ) : (executionResult?.items.length ?? 0) === 0 ? (
                        <TabState
                          icon={<Activity className="h-12 w-12" />}
                          title={t('monitoring.execution.empty')}
                        />
                      ) : !visibleRows.length ? (
                        <div
                          role="status"
                          className="flex h-full flex-col items-center justify-center gap-3 text-sm text-muted-foreground"
                        >
                          {t('indexUx.noMatches')}
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => setFind('')}
                          >
                            {t('common.clear')}
                          </Button>
                        </div>
                      ) : (
                        <ExecutionTable
                          rows={visibleRows}
                          selectedId={selectedExecution?.id}
                          onSelect={setSelectedExecution}
                        />
                      )}
                    </div>
                    {executionResult &&
                      executionResult.total > EXECUTIONS_PAGE_SIZE && (
                        <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-3 sm:px-6">
                          <Button
                            variant="outline"
                            size="sm"
                            disabled={executionOffset === 0}
                            onClick={() =>
                              setExecutionOffset(
                                Math.max(
                                  0,
                                  executionOffset - EXECUTIONS_PAGE_SIZE,
                                ),
                              )
                            }
                          >
                            {t('operationTrace.previousPage')}
                          </Button>
                          <span className="text-xs text-muted-foreground">
                            {executionOffset + 1}–
                            {Math.min(
                              executionOffset + EXECUTIONS_PAGE_SIZE,
                              executionResult.total,
                            )}{' '}
                            / {executionResult.total}
                          </span>
                          <Button
                            variant="outline"
                            size="sm"
                            disabled={!executionResult.has_more}
                            onClick={() =>
                              setExecutionOffset(
                                executionOffset + EXECUTIONS_PAGE_SIZE,
                              )
                            }
                          >
                            {t('operationTrace.nextPage')}
                          </Button>
                        </div>
                      )}
                  </>
                )}
              </TabsContent>

              <TabsContent
                value="modelCalls"
                className="m-0 min-h-0 flex-1 overflow-y-auto p-3 sm:p-6"
              >
                <div>
                  {loading && <TabState loading rows={6} />}

                  {!loading &&
                    data &&
                    data.modelCalls &&
                    data.modelCalls.length > 0 && (
                      <div className="space-y-4">
                        {data.modelCalls.map((call) => {
                          // A recorded call names the record it belongs to, so
                          // the whole card opens it; without a match the card
                          // stays static instead of pretending to be a link.
                          const target = call.messageId;
                          const openTarget = () => {
                            if (target) jumpToMessage(target);
                          };
                          return (
                            <Card
                              key={call.id}
                              role={target ? 'button' : undefined}
                              tabIndex={target ? 0 : undefined}
                              aria-label={
                                target
                                  ? t('monitoring.execution.detail.openObject')
                                  : undefined
                              }
                              onClick={target ? openTarget : undefined}
                              onKeyDown={
                                target
                                  ? (
                                      event: React.KeyboardEvent<HTMLDivElement>,
                                    ) => {
                                      if (
                                        event.key === 'Enter' ||
                                        event.key === ' '
                                      ) {
                                        event.preventDefault();
                                        openTarget();
                                      }
                                    }
                                  : undefined
                              }
                              className={cn(
                                'gap-0 px-4 py-4 transition-all duration-200 sm:px-5 sm:py-5',
                                target &&
                                  'cursor-pointer hover:bg-muted/40 focus-visible:ring-ring/50 focus-visible:ring-[3px] focus-visible:outline-none',
                              )}
                            >
                              <div className="flex justify-between items-start mb-3">
                                <div className="flex-1">
                                  {/* The stored id is the owning record: a
                                      Pipeline's message, or an Agent run's id
                                      that the card itself opens. */}
                                  {call.messageId && (
                                    <div className="flex items-center gap-2 mb-1">
                                      <span className="text-xs text-muted-foreground font-mono">
                                        Query ID: {call.messageId}
                                      </span>
                                      <Button
                                        variant="ghost"
                                        size="sm"
                                        className="h-5 px-1.5 text-xs"
                                        onClick={(event) => {
                                          // The card itself opens the call's
                                          // record; this button is the more
                                          // specific message target.
                                          event.stopPropagation();
                                          jumpToMessage(call.messageId!);
                                        }}
                                      >
                                        <ExternalLink className="w-3 h-3 mr-1" />
                                        {t(
                                          'monitoring.messageList.viewConversation',
                                        )}
                                      </Button>
                                    </div>
                                  )}
                                  <div className="flex items-center gap-2 mb-2">
                                    {/* Model Type Badge */}
                                    <Badge
                                      variant="outline"
                                      className={
                                        call.modelType === 'llm'
                                          ? 'bg-blue-100 text-blue-800 dark:bg-blue-900 dark:text-blue-200'
                                          : 'bg-purple-100 text-purple-800 dark:bg-purple-900 dark:text-purple-200'
                                      }
                                    >
                                      {call.modelType === 'llm'
                                        ? t('monitoring.modelCalls.llmModel')
                                        : t(
                                            'monitoring.modelCalls.embeddingModel',
                                          )}
                                    </Badge>
                                    {/* Call Type Badge for Embedding */}
                                    {call.modelType === 'embedding' &&
                                      call.callType && (
                                        <Badge
                                          variant="outline"
                                          className={
                                            call.callType === 'retrieve'
                                              ? 'bg-cyan-100 text-cyan-800 dark:bg-cyan-900 dark:text-cyan-200'
                                              : 'bg-amber-100 text-amber-800 dark:bg-amber-900 dark:text-amber-200'
                                          }
                                        >
                                          {call.callType === 'retrieve'
                                            ? t(
                                                'monitoring.modelCalls.retrieveCall',
                                              )
                                            : t(
                                                'monitoring.modelCalls.embeddingCall',
                                              )}
                                        </Badge>
                                      )}
                                    {/* Status Badge */}
                                    <Badge
                                      variant="outline"
                                      className={
                                        call.status === 'success'
                                          ? 'bg-green-100 text-green-800 dark:bg-green-900 dark:text-green-200'
                                          : 'bg-red-100 text-red-800 dark:bg-red-900 dark:text-red-200'
                                      }
                                    >
                                      {call.status}
                                    </Badge>
                                  </div>
                                  {/* Model Name */}
                                  <div className="font-medium text-sm text-foreground mb-2">
                                    {call.modelName}
                                  </div>
                                  {/* Context Info - only for LLM calls */}
                                  {call.modelType === 'llm' &&
                                    call.botName &&
                                    call.pipelineName && (
                                      <div className="text-xs text-muted-foreground mb-1">
                                        {call.botName} → {call.pipelineName}
                                      </div>
                                    )}
                                  {/* Token Info */}
                                  <div className="text-xs text-muted-foreground space-y-1">
                                    <div className="flex flex-wrap gap-4">
                                      {call.modelType === 'llm' &&
                                        call.tokens && (
                                          <>
                                            <span>
                                              {t(
                                                'monitoring.llmCalls.inputTokens',
                                              )}
                                              : {call.tokens.input}
                                            </span>
                                            <span>
                                              {t(
                                                'monitoring.llmCalls.outputTokens',
                                              )}
                                              : {call.tokens.output}
                                            </span>
                                            <span>
                                              {t(
                                                'monitoring.llmCalls.totalTokens',
                                              )}
                                              : {call.tokens.total}
                                            </span>
                                          </>
                                        )}
                                      {call.modelType === 'embedding' && (
                                        <>
                                          <span>
                                            {t(
                                              'monitoring.embeddingCalls.promptTokens',
                                            )}
                                            : {call.promptTokens}
                                          </span>
                                          <span>
                                            {t(
                                              'monitoring.embeddingCalls.totalTokens',
                                            )}
                                            : {call.totalTokens}
                                          </span>
                                          <span>
                                            {t(
                                              'monitoring.embeddingCalls.inputCount',
                                            )}
                                            : {call.inputCount}
                                          </span>
                                        </>
                                      )}
                                      <span>
                                        {t('monitoring.llmCalls.duration')}:{' '}
                                        {call.duration}ms
                                      </span>
                                      {call.cost && (
                                        <span>
                                          {t('monitoring.llmCalls.cost')}: $
                                          {call.cost.toFixed(4)}
                                        </span>
                                      )}
                                    </div>
                                    {/* Knowledge Base Info for Embedding */}
                                    {call.modelType === 'embedding' &&
                                      call.knowledgeBaseId && (
                                        <div>
                                          {t(
                                            'monitoring.embeddingCalls.knowledgeBase',
                                          )}
                                          : {call.knowledgeBaseId}
                                        </div>
                                      )}
                                    {/* Query Text for Embedding Retrieve */}
                                    {call.modelType === 'embedding' &&
                                      call.queryText && (
                                        <div className="mt-2 p-2 bg-muted rounded text-sm">
                                          <span className="text-muted-foreground">
                                            {t(
                                              'monitoring.embeddingCalls.queryText',
                                            )}
                                            :{' '}
                                          </span>
                                          <span className="text-foreground">
                                            {call.queryText.length > 100
                                              ? call.queryText.substring(
                                                  0,
                                                  100,
                                                ) + '...'
                                              : call.queryText}
                                          </span>
                                        </div>
                                      )}
                                  </div>
                                  {call.errorMessage && (
                                    <div className="mt-2 text-xs text-red-600 dark:text-red-400">
                                      Error: {call.errorMessage}
                                    </div>
                                  )}
                                </div>
                                <span className="ml-4 flex items-center gap-1 text-xs text-muted-foreground whitespace-nowrap">
                                  {call.timestamp.toLocaleString(uiLocale())}
                                  {target && (
                                    <ChevronRight className="h-4 w-4" />
                                  )}
                                </span>
                              </div>
                            </Card>
                          );
                        })}
                      </div>
                    )}

                  {!loading &&
                    (!data ||
                      !data.modelCalls ||
                      data.modelCalls.length === 0) && (
                      <TabState
                        icon={<Sparkles className="h-12 w-12" />}
                        title={t('monitoring.modelCalls.noData')}
                      />
                    )}
                </div>
              </TabsContent>

              <TabsContent
                value="tokens"
                className="m-0 min-h-0 flex-1 overflow-y-auto p-3 sm:p-6"
              >
                <TokenMonitoring
                  mode={executionMode}
                  statusGroup={executionStatus}
                  botIds={
                    filterState.selectedBots.length > 0
                      ? filterState.selectedBots
                      : undefined
                  }
                  pipelineIds={
                    filterState.selectedPipelines.length > 0
                      ? filterState.selectedPipelines
                      : undefined
                  }
                  startTime={feedbackTimeRange.startTime}
                  endTime={feedbackTimeRange.endTime}
                  refreshKey={feedbackRefreshKey}
                />
              </TabsContent>

              <TabsContent
                value="feedback"
                className="m-0 min-h-0 flex-1 overflow-y-auto p-3 sm:p-6"
              >
                <div>
                  {loading && <TabState loading rows={6} />}

                  {!loading && (
                    <>
                      {/* Feedback Stats Cards */}
                      <div className="mb-6">
                        <FeedbackStatsCards
                          stats={feedbackStats}
                          loading={feedbackLoading}
                        />
                      </div>

                      {/* Feedback List */}
                      <h3 className="text-lg font-semibold text-foreground mb-4">
                        {t('monitoring.feedback.feedbackList')}
                      </h3>
                      <FeedbackList
                        feedback={feedbackList}
                        loading={feedbackLoading}
                        onViewMessage={jumpToMessage}
                      />
                    </>
                  )}
                </div>
              </TabsContent>

              <TabsContent
                value="errors"
                className="m-0 min-h-0 flex-1 overflow-y-auto p-3 sm:p-6"
              >
                <div>
                  {loading && <TabState loading rows={6} />}

                  {!loading &&
                    data &&
                    data.errors &&
                    data.errors.length > 0 && (
                      <div className="space-y-4">
                        {data.errors.map((error) => (
                          <Card
                            key={error.id}
                            className="gap-0 overflow-hidden bg-muted/50 py-0 transition-colors"
                          >
                            {/* Error Header - Always Visible */}
                            <div
                              className="p-3 cursor-pointer hover:bg-red-50 dark:hover:bg-red-950/50 transition-colors bg-red-50/50 dark:bg-red-950/30 sm:p-5"
                              onClick={() => toggleErrorExpand(error.id)}
                            >
                              <div className="flex items-start justify-between">
                                <div className="flex items-start flex-1">
                                  {/* Expand Icon */}
                                  <div className="mr-3 mt-0.5">
                                    {expandedErrorId === error.id ? (
                                      <ChevronDown className="w-5 h-5 text-red-500" />
                                    ) : (
                                      <ChevronRight className="w-5 h-5 text-red-500" />
                                    )}
                                  </div>

                                  {/* Error Info */}
                                  <div className="flex-1">
                                    {/* Query ID */}
                                    <div className="flex items-center gap-2 mb-1">
                                      <span className="text-xs text-muted-foreground font-mono">
                                        Query ID: {error.messageId || '-'}
                                      </span>
                                      {error.messageId && (
                                        <Button
                                          variant="ghost"
                                          size="sm"
                                          className="h-5 px-1.5 text-xs"
                                          onClick={(e) => {
                                            e.stopPropagation();
                                            jumpToMessage(error.messageId!);
                                          }}
                                        >
                                          <ExternalLink className="w-3 h-3 mr-1" />
                                          {t(
                                            'monitoring.messageList.viewConversation',
                                          )}
                                        </Button>
                                      )}
                                    </div>
                                    <div className="flex items-center gap-2 mb-2">
                                      <span className="font-medium text-sm text-red-700 dark:text-red-300">
                                        {error.errorType}
                                      </span>
                                      <span className="text-red-400">→</span>
                                      <span className="text-sm text-muted-foreground">
                                        {error.botName}
                                      </span>
                                      <span className="text-red-400">→</span>
                                      <span className="text-sm text-muted-foreground">
                                        {error.pipelineName}
                                      </span>
                                    </div>
                                    <p className="text-sm text-red-600 dark:text-red-400 line-clamp-2">
                                      {error.errorMessage}
                                    </p>
                                  </div>
                                </div>

                                {/* Timestamp */}
                                <div className="flex flex-col items-end gap-2 ml-4">
                                  <span className="text-xs text-muted-foreground whitespace-nowrap">
                                    {error.timestamp.toLocaleString(uiLocale())}
                                  </span>
                                </div>
                              </div>
                            </div>

                            {/* Expanded Details */}
                            {expandedErrorId === error.id && (
                              <div className="p-5 bg-background">
                                <div className="space-y-4 sm:pl-8">
                                  {/* Error Details */}
                                  <div className="bg-red-50 dark:bg-red-900/20 rounded-lg p-3">
                                    <h4 className="text-sm font-semibold text-red-700 dark:text-red-400 mb-3">
                                      {t('monitoring.errors.errorMessage')}
                                    </h4>
                                    <div className="text-sm text-red-600 dark:text-red-400 whitespace-pre-wrap break-words">
                                      {error.errorMessage}
                                    </div>
                                  </div>

                                  {/* Context Info */}
                                  <div className="bg-muted rounded-lg p-3">
                                    <h4 className="text-sm font-semibold text-foreground mb-3">
                                      {t('monitoring.messageList.viewDetails')}
                                    </h4>
                                    <div className="grid grid-cols-2 md:grid-cols-3 gap-2 text-xs">
                                      <div className="bg-background rounded p-2">
                                        <div className="text-muted-foreground">
                                          {t('monitoring.messageList.bot')}
                                        </div>
                                        <div className="font-medium text-foreground">
                                          {error.botName}
                                        </div>
                                      </div>
                                      <div className="bg-background rounded p-2">
                                        <div className="text-muted-foreground">
                                          {t('monitoring.messageList.pipeline')}
                                        </div>
                                        <div className="font-medium text-foreground">
                                          {error.pipelineName}
                                        </div>
                                      </div>
                                      {error.sessionId && (
                                        <div className="bg-background rounded p-2">
                                          <div className="text-muted-foreground">
                                            {t('monitoring.sessions.sessionId')}
                                          </div>
                                          <div className="font-medium text-foreground truncate">
                                            {error.sessionId}
                                          </div>
                                        </div>
                                      )}
                                    </div>
                                  </div>

                                  {/* Stack Trace */}
                                  {error.stackTrace && (
                                    <div className="bg-muted rounded-lg p-3">
                                      <h4 className="text-sm font-semibold text-foreground mb-3">
                                        {t('monitoring.errors.stackTrace')}
                                      </h4>
                                      <pre className="text-xs text-muted-foreground overflow-auto max-h-60 bg-background p-3 rounded whitespace-pre-wrap break-words">
                                        {error.stackTrace}
                                      </pre>
                                    </div>
                                  )}
                                </div>
                              </div>
                            )}
                          </Card>
                        ))}
                      </div>
                    )}

                  {!loading &&
                    (!data || !data.errors || data.errors.length === 0) && (
                      <TabState
                        icon={
                          <CheckCircle2 className="h-12 w-12 text-green-500 dark:text-green-600" />
                        }
                        title={t('monitoring.errors.noErrors')}
                      />
                    )}
                </div>
              </TabsContent>
            </Tabs>
          </div>
        </div>
      )}

      {/* Execution trace drawer */}
      <ExecutionDetailSheet
        row={selectedExecution}
        onSelect={setSelectedExecution}
        onClose={() => setSelectedExecution(null)}
      />
    </div>
  );
}

export default function MonitoringPage() {
  const workspace = useCurrentWorkspace()?.workspace.uuid;
  return (
    <Suspense fallback={<LoadingPage />}>
      <MonitoringPageContent key={workspace ?? 'pending'} />
    </Suspense>
  );
}
