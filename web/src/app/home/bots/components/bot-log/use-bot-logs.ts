import { useCallback, useEffect, useRef, useState } from 'react';
import { httpClient } from '@/app/infra/http/HttpClient';
import type { BotLog } from '@/app/infra/http/requestParam/bots/GetBotLogsResponse';

const PAGE_SIZE = 50;

/** Browsing historical logs pauses the live feed. Onboarding still needs the
 * inbound-message signal even when a user is reviewing an older log. */
export function useBotLogs(botId: string, onMessageReceived?: () => void) {
  const [logs, setLogs] = useState<BotLog[]>([]);
  const [live, setLive] = useState(true);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [hasMore, setHasMore] = useState(false);
  const [revision, reload] = useState(0);
  const listener = useRef(onMessageReceived);
  listener.current = onMessageReceived;
  const watching = !!onMessageReceived;
  const pageRequest = useRef(0);
  const cancelPage = useCallback(() => {
    pageRequest.current++;
  }, []);

  useEffect(() => {
    setLogs([]);
    setLoading(true);
    setLive(true);
    setFailed(false);
    setHasMore(false);
    return cancelPage;
  }, [botId, cancelPage]);

  useEffect(() => {
    if (!live && !watching) return;
    let timer: number | undefined;
    let current = true;
    async function refresh() {
      try {
        const response = await httpClient.getBotLogs(botId, {
          from_index: -1,
          max_count: PAGE_SIZE,
        });
        if (!current) return;
        if (response.logs.some((log) => !!log.message_session_id))
          listener.current?.();
        if (live) {
          setLogs([...response.logs].reverse());
          setFailed(false);
          setHasMore(response.total_count > response.logs.length);
        }
      } catch {
        if (current && live) setFailed(true);
      } finally {
        if (current) {
          if (live) setLoading(false);
          timer = window.setTimeout(refresh, 3000);
        }
      }
    }
    void refresh();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [botId, live, watching, revision]);

  const loadMore = useCallback(async () => {
    const last = logs.at(-1);
    if (!last || last.seq_id <= 0 || loading) return;
    setLive(false);
    setLoading(true);
    const request = ++pageRequest.current;
    try {
      const response = await httpClient.getBotLogs(botId, {
        from_index: last.seq_id - 1,
        max_count: PAGE_SIZE,
      });
      if (pageRequest.current !== request) return;
      const older = response.logs
        .filter((log) => log.seq_id < last.seq_id)
        .reverse();
      setLogs([...logs, ...older]);
      setHasMore(
        older.length > 0 && logs.length + older.length < response.total_count,
      );
      setFailed(false);
    } catch {
      if (pageRequest.current === request) setFailed(true);
    } finally {
      if (pageRequest.current === request) setLoading(false);
    }
  }, [logs, loading, botId]);
  function toggle(enabled: boolean) {
    cancelPage();
    setLive(enabled);
    setLoading(enabled && !logs.length);
  }
  function retry() {
    if (!live && logs.length && hasMore) void loadMore();
    else {
      toggle(true);
      reload((r) => r + 1);
    }
  }
  return { logs, live, toggle, hasMore, loadMore, failed, loading, retry };
}
