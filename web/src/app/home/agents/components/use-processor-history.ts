import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { ProcessorRun } from '@/app/infra/entities/api';
import { httpClient } from '@/app/infra/http/HttpClient';

// Plugin and command processors share the same history endpoint. Reading a
// processor or changing its settings must not depend on run history loading.
export function useProcessorHistory(
  id: string,
  visible: boolean,
  openRun: (run: ProcessorRun) => Promise<void>,
) {
  const { t } = useTranslation();
  const [runs, setRuns] = useState<ProcessorRun[]>([]);
  const [cursor, setCursor] = useState<number | null>(null);
  const [pagingRuns, setPagingRuns] = useState(false);
  const [state, setState] = useState<'idle' | 'loading' | 'ready' | 'error'>(
    'idle',
  );
  const request = useRef(0);

  const refreshRuns = useCallback(async () => {
    const version = ++request.current;
    setState('loading');
    setPagingRuns(false);
    try {
      const page = await httpClient.getProcessorRuns(id);
      if (version !== request.current) return;
      setRuns(page.items ?? []);
      setCursor(page.has_more ? page.next_cursor : null);
      setState('ready');
      if (page.items?.[0]) await openRun(page.items[0]);
    } catch {
      if (version === request.current) setState('error');
    }
  }, [id, openRun]);

  useEffect(() => {
    if (visible && state === 'idle') void refreshRuns();
  }, [visible, state, refreshRuns]);

  async function loadMoreRuns() {
    if (cursor === null || pagingRuns) return;
    const version = request.current;
    setPagingRuns(true);
    try {
      const page = await httpClient.getProcessorRuns(id, cursor);
      if (version !== request.current) return;
      setRuns((current) => [
        ...new Map(
          [...current, ...page.items].map((run) => [run.run_id, run]),
        ).values(),
      ]);
      setCursor(page.has_more ? page.next_cursor : null);
    } catch {
      if (version === request.current)
        toast.error(t('agents.eventProcessor.loadError'));
    } finally {
      if (version === request.current) setPagingRuns(false);
    }
  }

  return {
    state,
    runs,
    setRuns,
    cursor,
    pagingRuns,
    refreshRuns,
    loadMoreRuns,
  };
}
