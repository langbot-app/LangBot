import { useCallback, useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { backendClient } from '@/app/infra/http';
import { hasUnsavedChanges } from './unsaved-changes';

/** This page load; a duplicated tab gets its own. */
export const VIEWER_ID = `${Date.now().toString(36)}-${Math.random()
  .toString(36)
  .slice(2)}`;

const REPORT_EVERY = 2000;

type Command = { id: string; path: string; action?: string };
type Outcome = { id: string; opened: boolean; reason?: string };

/** Go to a page of this app without reloading it. */
export function useOpenPage() {
  const navigate = useNavigate();
  return useCallback(
    (path: string, action?: string): Omit<Outcome, 'id'> => {
      if (action) {
        // Settings open over the current page, which keeps its edits.
        const params = new URLSearchParams(window.location.search);
        params.set('action', action);
        navigate(`${window.location.pathname}?${params}`);
        return { opened: true };
      }
      const current = window.location.pathname + window.location.search;
      if (current === path) return { opened: true };
      if (hasUnsavedChanges())
        return { opened: false, reason: 'unsaved_changes' };
      navigate(path);
      return { opened: true };
    },
    [navigate],
  );
}

/**
 * Tells the server that this tab is showing a conversation, and opens the pages
 * the assistant asks this tab to open. Hidden tabs, collapsed panels and other
 * conversations do not report, so they are never asked.
 */
export function useAssistantView(conversationId: string | null) {
  const openPage = useOpenPage();
  const open = useRef(openPage);
  open.current = openPage;
  const report = useRef<() => void>(() => {});

  useEffect(() => {
    if (!conversationId) return;
    const url = `/api/v1/assistant/conversations/${encodeURIComponent(conversationId)}/view`;
    let ended = false;
    let busy = false;
    let again = false;
    let reported = false;
    let outcomes: Outcome[] = [];

    const send = (active: boolean, done: Outcome[]) =>
      backendClient.request<{ commands?: Command[] }>({
        method: 'POST',
        url,
        data: {
          viewer: VIEWER_ID,
          active,
          focused: active && document.hasFocus(),
          done,
        },
      });
    const leave = () => {
      if (!reported) return;
      reported = false;
      void send(false, []).catch(() => {});
    };
    const run = async () => {
      if (ended) return;
      if (document.visibilityState !== 'visible') return leave();
      if (busy) {
        again = true;
        return;
      }
      busy = true;
      const done = outcomes;
      outcomes = [];
      try {
        reported = true;
        const { commands } = await send(true, done);
        // Whoever stopped looking meanwhile is not taken anywhere.
        const showing = !ended && document.visibilityState === 'visible';
        for (const command of commands ?? [])
          outcomes.push({
            id: command.id,
            ...(showing
              ? open.current(command.path, command.action)
              : { opened: false, reason: 'not_viewing' }),
          });
        again ||= outcomes.length > 0;
      } catch {
        // Reports repeat; an answer that got lost counts as not given.
      } finally {
        busy = false;
        if (ended) {
          if (outcomes.length) void send(false, outcomes).catch(() => {});
        } else if (again) {
          again = false;
          void run();
        }
      }
    };
    report.current = () => void run();
    void run();
    const timer = window.setInterval(run, REPORT_EVERY);
    const now = () => void run();
    document.addEventListener('visibilitychange', now);
    window.addEventListener('focus', now);
    return () => {
      ended = true;
      report.current = () => {};
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', now);
      window.removeEventListener('focus', now);
      leave();
    };
  }, [conversationId]);

  /** The server has something for a tab; if it is this one, fetch it now. */
  return useCallback((viewer: string) => {
    if (viewer === VIEWER_ID) report.current();
  }, []);
}
