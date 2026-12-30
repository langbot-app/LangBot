import {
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
import { ModelCallRow, ErrorRow } from './components/record-rows';
import {
  ChevronDown,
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
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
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
  const { knowledgeBases } = useSidebarData();
  const knowledgeNames = useMemo(
    () => new Map(knowledgeBases.map(({ id, name }) => [id, name])),
    [knowledgeBases],
  );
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
          <div className="ml-auto flex shrink-0 items-center gap-2 [&_button]:h-9 @max-xs/monitoring:gap-1 @max-xs/monitoring:[&_button]:px-2">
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
                  <span className="min-w-8 text-right text-xs tabular-nums text-muted-foreground @max-xs/monitoring:sr-only">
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
                  className="w-11 @max-xs/monitoring:w-8 justify-center rounded-l-none border-0 border-l border-input bg-transparent px-2 shadow-none [&>svg:last-child]:hidden"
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
              <div className="flex min-w-0 items-center justify-between gap-2 px-3 pt-4 pb-1 @max-xs/monitoring:gap-1 @max-xs/monitoring:px-1 @3xl/monitoring:px-5">
                <TabsList
                  aria-label={t('indexUx.runs')}
                  className="h-auto min-w-0 max-w-full flex-wrap justify-start gap-0.5"
                >
                  {recordTabs.map(([key, title]) => (
                    <TabsTrigger
                      key={key}
                      value={key}
                      className="h-auto min-h-8 min-w-0 flex-auto px-2 py-1.5 @max-xs/monitoring:px-1 @max-lg/monitoring:basis-[30%] text-xs whitespace-normal wrap-anywhere @lg/monitoring:px-3 @lg/monitoring:text-sm @3xl/monitoring:px-4"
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

              {!loading && data && (
                <div
                  className="shrink-0 px-3 pt-2 text-xs text-muted-foreground empty:hidden @3xl/monitoring:px-5"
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
                className="m-0 min-h-0 flex-1 overflow-y-auto px-3 py-2 @lg/monitoring:px-5 @lg/monitoring:py-3"
              >
                <div>
                  {loading && <TabState loading rows={6} />}

                  {!loading &&
                    data &&
                    data.modelCalls &&
                    data.modelCalls.length > 0 && (
                      <ul className="divide-y divide-border/70">
                        {data.modelCalls.map((call) => (
                          <ModelCallRow
                            key={call.modelType + call.id}
                            call={call}
                            knowledgeName={
                              call.knowledgeBaseId
                                ? knowledgeNames.get(call.knowledgeBaseId)
                                : undefined
                            }
                            onOpen={jumpToMessage}
                          />
                        ))}
                      </ul>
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
                className="m-0 min-h-0 flex-1 overflow-y-auto px-3 py-2 @lg/monitoring:px-5 @lg/monitoring:py-3"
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
                className="m-0 min-h-0 flex-1 overflow-y-auto px-3 py-2 @lg/monitoring:px-5 @lg/monitoring:py-3"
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
                className="m-0 min-h-0 flex-1 overflow-y-auto px-3 py-2 @lg/monitoring:px-5 @lg/monitoring:py-3"
              >
                <div>
                  {loading && <TabState loading rows={6} />}

                  {!loading &&
                    data &&
                    data.errors &&
                    data.errors.length > 0 && (
                      <ul className="divide-y divide-border/70">
                        {data.errors.map((error) => (
                          <ErrorRow
                            key={error.id}
                            error={error}
                            onOpen={jumpToMessage}
                            expanded={expandedErrorId === error.id}
                            toggle={() => toggleErrorExpand(error.id)}
                          />
                        ))}
                      </ul>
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
