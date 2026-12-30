import { AssistantAction } from '../../../components/assistant/AssistantAction';
import { Badge } from '@/components/ui/badge';
import LoadErrorState from '@/components/LoadErrorState';
import React, { useState, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Button } from '@/components/ui/button';
import {
  ChevronRight,
  ChevronDown,
  ExternalLink,
  RefreshCw,
  MessageCircle,
  CheckCircle2,
  Monitor,
} from 'lucide-react';
import { useMonitoringData } from '@/app/home/monitoring/hooks/useMonitoringData';
import { ConversationTurnList } from '@/app/home/monitoring/components/ConversationTurnList';
import { buildConversationTurns } from '@/app/home/monitoring/utils/conversationTurns';
import { LoadingSpinner } from '@/components/ui/loading-spinner';

import { uiLocale } from '@/i18n/locale';
interface PipelineMonitoringTabProps {
  pipelineId: string;
  onNavigateToMonitoring?: () => void;
}

export default function PipelineMonitoringTab({
  pipelineId,
  onNavigateToMonitoring,
}: PipelineMonitoringTabProps) {
  const { t } = useTranslation();

  // Filter state - only show data for this pipeline, last 24 hours
  const filterState = useMemo(
    () => ({
      selectedBots: [],
      selectedPipelines: [pipelineId],
      timeRange: 'last24Hours' as const,
      customDateRange: null,
    }),
    [pipelineId],
  );

  const { data, loading, refetch, error } = useMonitoringData(filterState);

  const conversationTurns = useMemo(
    () =>
      data
        ? buildConversationTurns(
            data.messages,
            data.llmCalls,
            data.errors,
            data.toolCalls,
          )
        : [],
    [data],
  );
  const [expandedTurnId, setExpandedTurnId] = useState<string | null>(null);
  const [expandedErrorId, setExpandedErrorId] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<string>('messages');

  const toggleTurnExpand = (turnId: string) => {
    setExpandedTurnId(turnId);
  };

  const toggleErrorExpand = (errorId: string) => {
    if (expandedErrorId === errorId) {
      setExpandedErrorId(null);
    } else {
      setExpandedErrorId(errorId);
    }
  };

  const jumpToMessage = (messageId: string) => {
    setActiveTab('messages');

    const turn = conversationTurns.find((item) =>
      item.messages.some((message) => message.id === messageId),
    );

    if (turn) {
      setExpandedTurnId(turn.id);
    }
  };

  if (error) return <LoadErrorState onRetry={refetch} />;
  return (
    <div className="flex h-full w-full min-w-0 flex-col">
      {/* Header with refresh button */}
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-muted-foreground">
          {t('pipelines.monitoring.description')}
        </p>
        <div className="flex flex-wrap items-center gap-2">
          {onNavigateToMonitoring && (
            <Button
              variant="outline"
              size="sm"
              onClick={onNavigateToMonitoring}
            >
              <ExternalLink className="size-4" />
              {t('pipelines.monitoring.detailedLogs')}
            </Button>
          )}
          <Button variant="outline" size="sm" onClick={refetch}>
            <RefreshCw className="size-4" />
            {t('monitoring.refreshData')}
          </Button>
        </div>
      </div>

      {/* Overview Stats */}
      {data && (
        <div className="mb-4 grid grid-cols-3 gap-3 rounded-(--lb-radius-card) bg-muted py-2">
          <div className="min-w-0 px-2 py-1 wrap-anywhere @lg/history:px-5 @lg/history:py-3">
            <div className="text-sm text-muted-foreground">
              {t('monitoring.totalMessages')}
            </div>
            <div className="text-lg font-semibold tabular-nums @lg/history:text-2xl text-foreground mt-1">
              {data.overview.totalMessages.toLocaleString(uiLocale())}
            </div>
          </div>
          <div className="min-w-0 px-2 py-1 wrap-anywhere @lg/history:px-5 @lg/history:py-3">
            <div className="text-sm text-muted-foreground">
              {t('monitoring.successRate')}
            </div>
            <div className="text-lg font-semibold tabular-nums @lg/history:text-2xl text-foreground mt-1">
              {data.overview.totalMessages &&
              Number.isFinite(data.overview.successRate)
                ? data.overview.successRate.toFixed(1) + '%'
                : '—'}
            </div>
          </div>
          <button
            type="button"
            className="group min-w-0 cursor-pointer px-2 py-1 text-left wrap-anywhere focus-visible:outline-ring @lg/history:px-5 @lg/history:py-3"
            onClick={() => setActiveTab('errors')}
          >
            <span className="block text-sm text-muted-foreground group-hover:text-(--lb-link)">
              {t('monitoring.tabs.errors')}
            </span>
            <span className="mt-1 flex items-center gap-1 text-lg font-semibold tabular-nums @lg/history:text-2xl">
              <span
                className={
                  data.totalCount.errors ? 'text-red-700 dark:text-red-400' : ''
                }
              >
                {(data.totalCount.errors ?? data.errors.length).toLocaleString(
                  uiLocale(),
                )}
              </span>
              <ChevronRight
                aria-hidden
                className="size-4 text-muted-foreground"
              />
            </span>
          </button>
        </div>
      )}

      {/* Tabs */}
      <Tabs
        value={activeTab}
        onValueChange={setActiveTab}
        className="flex-1 flex flex-col min-h-0"
      >
        <TabsList className="mb-4 max-w-full justify-start overflow-x-auto">
          <TabsTrigger value="messages" className="sm:px-4">
            {t('monitoring.tabs.messages')}
          </TabsTrigger>
          <TabsTrigger value="errors" className="sm:px-4">
            {t('monitoring.tabs.errors')}
          </TabsTrigger>
          <TabsTrigger value="llmCalls" className="sm:px-4">
            {t('monitoring.tabs.modelCalls')}
          </TabsTrigger>
        </TabsList>

        <div className="flex-1 overflow-y-auto min-h-0">
          {/* Messages Tab */}
          <TabsContent value="messages" className="m-0 h-full">
            {loading && (
              <div className="py-12 flex justify-center">
                <LoadingSpinner text={t('monitoring.messageList.loading')} />
              </div>
            )}

            {!loading && data && conversationTurns.length > 0 && (
              <ConversationTurnList
                turns={conversationTurns}
                expandedTurnId={expandedTurnId}
                onToggleTurn={toggleTurnExpand}
              />
            )}

            {!loading && (!data || conversationTurns.length === 0) && (
              <div className="text-center text-muted-foreground py-16">
                <MessageCircle className="size-10 mx-auto mb-3 text-muted-foreground/50" />
                <p className="text-base font-medium">
                  {t('monitoring.messageList.noMessages')}
                </p>
              </div>
            )}
          </TabsContent>

          {/* Errors Tab */}
          <TabsContent value="errors" className="m-0 h-full">
            {loading && (
              <div className="py-12 flex justify-center">
                <LoadingSpinner text={t('common.loading')} />
              </div>
            )}

            {!loading && data && data.errors && data.errors.length > 0 && (
              <div className="space-y-3">
                {data.errors.map((error) => (
                  <div
                    key={error.id}
                    className="border border-destructive/30 rounded-(--lb-radius-card) overflow-hidden"
                  >
                    <button
                      type="button"
                      onClick={() => toggleErrorExpand(error.id)}
                      aria-expanded={expandedErrorId === error.id}
                      className="flex w-full cursor-pointer items-start gap-3 p-4 text-left transition-colors hover:bg-muted/60"
                    >
                      {expandedErrorId === error.id ? (
                        <ChevronDown className="mt-1 size-4 shrink-0 text-red-500" />
                      ) : (
                        <ChevronRight className="mt-1 size-4 shrink-0 text-red-500" />
                      )}
                      <span className="min-w-0 flex-1 wrap-anywhere">
                        <span className="mb-1 flex flex-wrap items-center justify-between gap-2">
                          <span className="text-sm font-medium text-red-700 dark:text-red-300">
                            {error.errorType}
                          </span>
                          <time className="text-xs text-muted-foreground">
                            {error.timestamp.toLocaleString(uiLocale())}
                          </time>
                        </span>
                        {expandedErrorId !== error.id && (
                          <span className="line-clamp-2 text-sm text-muted-foreground">
                            {error.errorMessage}
                          </span>
                        )}
                      </span>
                    </button>
                    {expandedErrorId === error.id && (
                      <div className="p-4 pt-1">
                        <div className="space-y-3">
                          <div className="flex flex-wrap items-center gap-2">
                            <AssistantAction
                              task="diagnose"
                              reference={
                                t('monitoring.tabs.errors') + ' · ' + error.id
                              }
                            />
                            {error.messageId && (
                              <Button
                                variant="outline"
                                size="sm"
                                onClick={() => jumpToMessage(error.messageId!)}
                              >
                                <ExternalLink className="size-4" />
                                {t('monitoring.messageList.viewConversation')}
                              </Button>
                            )}
                          </div>
                          <div className="bg-red-50 dark:bg-red-900/20 rounded-lg p-3">
                            <h4 className="text-sm font-semibold text-red-700 dark:text-red-400 mb-2">
                              {t('monitoring.errors.errorMessage')}
                            </h4>
                            <div className="text-sm text-red-600 dark:text-red-400 whitespace-pre-wrap break-words">
                              {error.errorMessage}
                            </div>
                          </div>

                          {error.stackTrace && (
                            <div className="bg-muted rounded-lg p-3">
                              <h4 className="text-sm font-semibold text-foreground mb-2">
                                {t('monitoring.errors.stackTrace')}
                              </h4>
                              <pre className="text-xs text-muted-foreground overflow-auto max-h-60 bg-card p-2 rounded whitespace-pre-wrap break-words">
                                {error.stackTrace}
                              </pre>
                            </div>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}

            {!loading &&
              (!data || !data.errors || data.errors.length === 0) && (
                <div className="text-center text-muted-foreground py-16">
                  <CheckCircle2 className="size-10 mx-auto mb-3 text-green-300 dark:text-green-600" />
                  <p className="text-base font-medium text-green-600 dark:text-green-400">
                    {t('monitoring.errors.noErrors')}
                  </p>
                </div>
              )}
          </TabsContent>

          {/* LLM Calls Tab */}
          <TabsContent value="llmCalls" className="m-0 h-full">
            {loading && (
              <div className="py-12 flex justify-center">
                <LoadingSpinner text={t('common.loading')} />
              </div>
            )}

            {!loading && data && data.llmCalls && data.llmCalls.length > 0 && (
              <div className="space-y-3">
                {data.llmCalls.map((call) => (
                  <div
                    key={call.id}
                    className="rounded-(--lb-radius-card) bg-muted/70 p-4"
                  >
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0 flex-auto wrap-anywhere">
                        <div className="mb-2 flex flex-wrap items-center gap-2">
                          <Badge status={call.status}>
                            {t('monitoring.pipelineTrace.' + call.status)}
                          </Badge>
                          <span className="text-sm font-medium text-foreground">
                            {call.modelName}
                          </span>
                          {call.status === 'error' && (
                            <AssistantAction
                              task="diagnose"
                              reference={
                                t('monitoring.tabs.modelCalls') +
                                ' · ' +
                                call.id
                              }
                            />
                          )}
                        </div>
                        <div className="text-xs text-muted-foreground space-y-1">
                          <div className="flex flex-wrap gap-4">
                            <span>
                              {t('monitoring.llmCalls.inputTokens')}:{' '}
                              {call.tokens.input}
                            </span>
                            <span>
                              {t('monitoring.llmCalls.outputTokens')}:{' '}
                              {call.tokens.output}
                            </span>
                            <span>
                              {t('monitoring.llmCalls.totalTokens')}:{' '}
                              {call.tokens.total}
                            </span>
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
                        </div>
                        {call.errorMessage && (
                          <div className="mt-2 text-xs text-red-600 dark:text-red-400">
                            {call.errorMessage}
                          </div>
                        )}
                      </div>
                      <span className="text-xs text-muted-foreground">
                        {call.timestamp.toLocaleString(uiLocale())}
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            )}

            {!loading &&
              (!data || !data.llmCalls || data.llmCalls.length === 0) && (
                <div className="text-center text-muted-foreground py-16">
                  <Monitor className="size-10 mx-auto mb-3 text-muted-foreground/50" />
                  <p className="text-base font-medium">
                    {t('monitoring.llmCalls.noData')}
                  </p>
                </div>
              )}
          </TabsContent>
        </div>
      </Tabs>
    </div>
  );
}
