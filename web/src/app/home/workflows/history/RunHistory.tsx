import { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ChevronLeft, ChevronRight, History, RefreshCw } from 'lucide-react';
import { backendClient } from '@/app/infra/http';
import type { WorkflowExecution } from '@/app/infra/entities/api';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import {
  ExecutionDetail,
  StatusDot,
  formatDuration,
  formatStartedAt,
  triggerLabel,
} from './ExecutionDetail';

const PAGE_SIZE = 20;

export default function RunHistory({ workflowId }: { workflowId: string }) {
  const { t } = useTranslation();
  const [executions, setExecutions] = useState<WorkflowExecution[]>([]);
  // Below the two-column width, the list and one run take turns.
  const [searchParams] = useSearchParams();
  const wanted = searchParams.get('run');
  const [reading, setReading] = useState(!!wanted);
  const [selected, setSelected] = useState<WorkflowExecution>();
  const [target, setTarget] = useState<string>();
  const [detailError, setDetailError] = useState(false);
  const latestDetail = useRef(0);
  const latestList = useRef(0);
  const [error, setError] = useState('');
  const [offset, setOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);

  const select = useCallback(
    async (uuid: string) => {
      const request = ++latestDetail.current;
      setTarget(uuid);
      setSelected(undefined);
      setDetailError(false);
      try {
        const { execution } = await backendClient.getWorkflowExecution(
          workflowId,
          uuid,
        );
        if (request === latestDetail.current) setSelected(execution);
      } catch {
        if (request === latestDetail.current) setDetailError(true);
      }
    },
    [workflowId],
  );

  const load = useCallback(async () => {
    const request = ++latestList.current;
    const previousDetail = latestDetail.current;
    setLoading(true);
    try {
      const result = await backendClient.getWorkflowExecutions(
        workflowId,
        PAGE_SIZE,
        offset,
      );
      if (request !== latestList.current) return;
      setExecutions(result.executions);
      setTotal(result.total);
      setError('');
      if (previousDetail !== latestDetail.current) return;
      if (wanted && offset === 0) void select(wanted);
      else if (result.executions[0]) void select(result.executions[0].uuid);
      else setSelected(undefined);
    } catch (error) {
      if (request === latestList.current) setError(String(error));
    } finally {
      if (request === latestList.current) setLoading(false);
    }
  }, [workflowId, offset, select, wanted]);

  useEffect(() => {
    void load();
  }, [load]);

  if (executions.length === 0) {
    if (loading || error)
      return (
        <div
          role={error ? 'alert' : 'status'}
          className="flex h-full min-h-44 flex-col items-center justify-center gap-3 text-sm text-muted-foreground"
        >
          {t(error ? 'common.loadFailedTitle' : 'common.loading')}
          {error && (
            <Button variant="outline" size="sm" onClick={() => void load()}>
              {t('common.retry')}
            </Button>
          )}
        </div>
      );

    return (
      <div className="flex h-full min-h-80 flex-col items-center justify-center gap-3 rounded-(--lb-radius-card) bg-muted p-8 text-center">
        <History className="size-8 text-muted-foreground" />
        <p className="text-sm font-medium">{t('workflows.run.noExecutions')}</p>
        <p className="max-w-sm text-sm text-muted-foreground">
          {t('workflows.run.noExecutionsHint')}
        </p>
      </div>
    );
  }

  return (
    <div className="grid h-full min-h-0 gap-5 @3xl/history:grid-cols-[minmax(15rem,0.8fr)_minmax(0,2fr)]">
      <div
        className={cn(
          'flex min-h-0 flex-col rounded-(--lb-radius-card) bg-muted',
          reading && '@max-3xl/history:hidden',
        )}
      >
        <div className="flex items-center justify-between gap-2 px-4 py-3">
          <span className="text-sm font-medium">
            {t('workflows.run.total', { count: total })}
          </span>
          <Button
            variant="ghost"
            size="icon"
            className="size-8"
            aria-label={t('common.refresh')}
            disabled={loading}
            onClick={() => void load()}
          >
            <RefreshCw className={cn('size-4', loading && 'animate-spin')} />
          </Button>
        </div>
        {error && (
          <p role="alert" className="px-3 py-2 text-sm text-destructive">
            {error}
          </p>
        )}
        <div className="min-h-0 flex-1 space-y-1 overflow-y-auto p-1.5">
          {executions.map((execution) => {
            const active = target === execution.uuid;
            return (
              <Button
                key={execution.uuid}
                type="button"
                variant="ghost"
                aria-pressed={active}
                data-testid="workflow-execution-row"
                className={cn(
                  'h-auto w-full justify-start gap-3 rounded-(--lb-radius-button) px-3 py-3 text-left font-normal whitespace-normal hover:bg-card',
                  active && 'bg-card text-(--lb-link) shadow-xs',
                )}
                onClick={() => {
                  setReading(true);
                  void select(execution.uuid);
                }}
              >
                <span className="min-w-0 flex-1 space-y-1">
                  <span className="flex items-center gap-2">
                    <span className="min-w-0 flex-1 truncate text-sm font-medium">
                      {execution.input_text ||
                        triggerLabel(execution.trigger, t)}
                    </span>
                    <span className="inline-flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground">
                      <StatusDot status={execution.status} />
                      {t(`workflows.run.status.${execution.status}`, {
                        defaultValue: execution.status,
                      })}
                    </span>
                  </span>
                  <span className="flex items-center justify-between gap-1 text-xs tabular-nums text-muted-foreground">
                    <span className="truncate">
                      {formatStartedAt(execution.started_at)}
                    </span>
                    <span className="shrink-0">
                      {formatDuration(execution.duration_ms)}
                    </span>
                  </span>
                </span>
              </Button>
            );
          })}
        </div>
        {total > PAGE_SIZE && (
          <div className="flex items-center justify-between px-4 py-3 text-xs text-muted-foreground">
            <Button
              variant="ghost"
              size="icon"
              className="size-7"
              aria-label={t('common.previous')}
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              <ChevronLeft className="size-4" />
            </Button>
            <span className="tabular-nums">
              {offset + 1}–{Math.min(offset + PAGE_SIZE, total)} / {total}
            </span>
            <Button
              variant="ghost"
              size="icon"
              className="size-7"
              aria-label={t('common.next')}
              disabled={offset + PAGE_SIZE >= total}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              <ChevronRight className="size-4" />
            </Button>
          </div>
        )}
      </div>
      <div
        className={cn(
          'min-h-0 overflow-y-auto',
          !reading && '@max-3xl/history:hidden',
        )}
      >
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="mb-2 @3xl/history:hidden"
          onClick={() => setReading(false)}
        >
          <ChevronLeft className="size-4" />
          {t('workflows.runsTab')}
        </Button>
        {selected ? (
          <ExecutionDetail key={selected.uuid} execution={selected} />
        ) : detailError && target ? (
          <div
            role="alert"
            className="flex min-h-44 flex-col items-center justify-center gap-3 text-sm text-muted-foreground"
          >
            {t('common.loadFailedTitle')}
            <Button
              size="sm"
              variant="outline"
              onClick={() => void select(target)}
            >
              {t('common.retry')}
            </Button>
          </div>
        ) : (
          <div
            role="status"
            className="flex h-full min-h-44 items-center justify-center text-sm text-muted-foreground"
          >
            {t(target ? 'common.loading' : 'workflows.run.selectExecution')}
          </div>
        )}
      </div>
    </div>
  );
}
