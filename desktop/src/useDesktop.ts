import { invoke } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import { useCallback, useEffect, useRef, useState } from 'react';
import { LBCTL_STEPS } from './i18n';

export type Phase =
  | 'not_installed'
  | 'installing'
  | 'starting'
  | 'running'
  | 'stopping'
  | 'stopped'
  | 'upgrading'
  | 'restarting'
  | 'configuring';

export interface Status {
  phase: Phase;
  version: string | null;
  endpoint: string | null;
  instance_dir: string;
  last_error: string | null;
  app_version: string;
}

export type Op = 'install' | 'start' | 'stop' | 'restart' | 'upgrade';

interface LogEvent {
  op: string;
  line: string;
}

const MAX_LOG_LINES = 300;

/** Status polling plus the live lbctl step log of the current operation. */
export function useDesktop() {
  const [status, setStatus] = useState<Status | null>(null);
  const [opLog, setOpLog] = useState<string[]>([]);
  const [doneSteps, setDoneSteps] = useState(0);
  const [failedStep, setFailedStep] = useState<number | null>(null);
  const [opStartedAt, setOpStartedAt] = useState<number | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const mounted = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const next = await invoke<Status>('status');
      if (mounted.current) setStatus(next);
    } catch (error) {
      if (mounted.current) setActionError(String(error));
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    refresh();
    const timer = window.setInterval(refresh, 2000);
    const unlisten = [
      listen<Status>('status', (event) => setStatus(event.payload)),
      listen<LogEvent>('lbctl-log', (event) => {
        const { line } = event.payload;
        setOpLog((lines) => [...lines, line].slice(-MAX_LOG_LINES));
        // Step lines look like "  ✓ Download uv   3.8s" / "  ✗ ...".
        const match = line.match(/^\s*([✓✗])\s+(.+?)\s{2,}[\d.]+s\s*$/u);
        if (event.payload.op === 'install' && match) {
          const title = match[2].trim();
          const index = LBCTL_STEPS.findIndex((names) => names.includes(title));
          if (index >= 0) {
            if (match[1] === '✓') setDoneSteps((done) => Math.max(done, index + 1));
            else setFailedStep(index);
          }
        }
      }),
    ];
    return () => {
      mounted.current = false;
      window.clearInterval(timer);
      unlisten.forEach((p) => p.then((off) => off()));
    };
  }, [refresh]);

  const run = useCallback(
    async (op: Op) => {
      setActionError(null);
      setOpLog([]);
      setDoneSteps(0);
      setFailedStep(null);
      setOpStartedAt(Date.now());
      try {
        await invoke(op);
      } catch (error) {
        setActionError(String(error));
      }
      refresh();
    },
    [refresh],
  );

  const call = useCallback(async (command: string, args?: Record<string, unknown>) => {
    try {
      setActionError(null);
      await invoke(command, args);
    } catch (error) {
      setActionError(String(error));
    }
  }, []);

  return { status, opLog, doneSteps, failedStep, opStartedAt, actionError, run, call };
}

/** Seconds since `since`, re-rendering every second while `active`. */
export function useElapsed(since: number | null, active: boolean): number {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return since ? Math.max(0, Math.round((now - since) / 1000)) : 0;
}
