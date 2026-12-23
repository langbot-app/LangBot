import { invoke } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import { useCallback, useEffect, useRef, useState } from 'react';

export type Phase =
  | 'not_installed'
  | 'installing'
  | 'starting'
  | 'running'
  | 'stopping'
  | 'stopped'
  | 'upgrading'
  | 'restarting'
  | 'configuring'
  | 'migrating'
  | 'updating_app';

export interface Status {
  phase: Phase;
  version: string | null;
  endpoint: string | null;
  instance_dir: string;
  last_error: string | null;
  app_version: string;
}

export type Op = 'install' | 'start' | 'stop' | 'restart' | 'upgrade' | 'migrate';

interface LogEvent {
  op: string;
  line: string;
}

const MAX_LOG_LINES = 300;
/** ✓ lines lbctl prints per operation, one per step and always in the same
 * order. install (native): prerequisites, uv, Python, packages, service,
 * health. upgrade (native): see UPGRADE_STAGE_ENDS in Updates.tsx. */
const STEP_LINES: Record<string, number> = { install: 6, upgrade: 13 };

/** Status polling plus the live lbctl step log of the current operation. */
export function useDesktop() {
  const [status, setStatus] = useState<Status | null>(null);
  const [opLog, setOpLog] = useState<string[]>([]);
  const [doneSteps, setDoneSteps] = useState(0);
  const [failedStep, setFailedStep] = useState<number | null>(null);
  const [opStartedAt, setOpStartedAt] = useState<number | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  // Latest non-step lbctl line (uv download lines, probes...) and the
  // package download counter shown while dependencies install.
  const [live, setLive] = useState('');
  const [downloads, setDownloads] = useState({ started: 0, done: 0 });
  const mounted = useRef(true);
  const stepCount = useRef(0);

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
        if (!match) {
          setLive(line.trim());
          const pkg = packageDownload(line);
          if (pkg === 'started') setDownloads((d) => ({ ...d, started: d.started + 1 }));
          if (pkg === 'done') setDownloads((d) => ({ ...d, done: d.done + 1 }));
        }
        // lbctl prints one ✓/✗ line per step, always in the same order, and
        // localizes the titles; count lines instead of matching titles so
        // every UI language works. Later lines of the same operation (after
        // install: autostart, start) are past the known steps and ignored.
        const lines = STEP_LINES[event.payload.op];
        if (lines && match) {
          const index = Math.min(stepCount.current, lines - 1);
          if (match[1] === '✓') {
            stepCount.current = Math.min(lines, stepCount.current + 1);
            setDoneSteps(stepCount.current);
          } else if (stepCount.current < lines) {
            setFailedStep(index);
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
    async (op: Op, args?: Record<string, unknown>) => {
      setActionError(null);
      setOpLog([]);
      setDoneSteps(0);
      setFailedStep(null);
      stepCount.current = 0;
      setLive('');
      setDownloads({ started: 0, done: 0 });
      setOpStartedAt(Date.now());
      try {
        await invoke(op, args);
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

  return { status, opLog, doneSteps, failedStep, opStartedAt, actionError, live, downloads, run, call };
}

/** uv package lines: "Downloading litellm (53.9MiB)" / " Downloaded litellm".
 * Python interpreter downloads and lbctl's own URL downloads don't count. */
export function packageDownload(line: string): 'started' | 'done' | null {
  const match = line.match(/^\s*(Downloading|Downloaded)\s+(\S+)/);
  if (!match || /^(https?:|cpython-)/.test(match[2])) return null;
  if (match[1] === 'Downloading') return /\(\d[\d.]*\s*[KMG]i?B\)\s*$/.test(line) ? 'started' : null;
  return 'done';
}

/** Last Core log line without timestamp, level, source and request tags. */
export function cleanCoreLine(line: string): string {
  return line
    .replace(/^\[[^\]]*\]\s+[A-Z]+\s+/, '')
    .replace(/^(?:\[[^\]]*\]\s*)?[\w.<>]+\s+\([\w./-]+:\d+\)\s*/, '')
    .replace(/\([\w./-]+:\d+\)\s*/g, '')
    .replace(/\[[^\]]*\]\s*/g, '')
    .trim()
    .slice(0, 160);
}

/** Polls the newest Core log line while `active` (first start / health check
 * prints nothing through lbctl for a minute or more). */
export function useCoreLogLine(active: boolean): string {
  const [line, setLine] = useState('');
  useEffect(() => {
    if (!active) {
      setLine('');
      return;
    }
    const load = () =>
      invoke<string>('log_tail', { lines: 1 })
        .then((text) => setLine(cleanCoreLine(text.split('\n').pop() ?? '')))
        .catch(() => {});
    load();
    const timer = window.setInterval(load, 1500);
    return () => window.clearInterval(timer);
  }, [active]);
  return line;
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

/** "12.3 MB" style sizes. */
export function formatBytes(bytes: number): string {
  if (bytes >= 1 << 30) return `${(bytes / (1 << 30)).toFixed(2)} GB`;
  if (bytes >= 1 << 20) return `${(bytes / (1 << 20)).toFixed(1)} MB`;
  return `${Math.max(0, Math.round(bytes / 1024))} KB`;
}

/**
 * Download progress while uv installs packages, from the growth of lbctl's
 * uv cache: bytes fetched since `active` turned on and the rate over the last
 * ~10 s. uv itself prints nothing while it resolves and fetches.
 */
export function useDownloadProgress(active: boolean): { bytes: number; rate: number } | null {
  const [progress, setProgress] = useState<{ bytes: number; rate: number } | null>(null);
  useEffect(() => {
    if (!active) {
      setProgress(null);
      return;
    }
    let baseline: number | null = null;
    const samples: { at: number; bytes: number }[] = [];
    let stopped = false;
    const sample = async () => {
      try {
        const bytes = await invoke<number>('download_bytes');
        if (stopped) return;
        const at = Date.now();
        if (baseline === null) baseline = bytes;
        samples.push({ at, bytes });
        while (samples.length > 1 && at - samples[0].at > 10_000) samples.shift();
        const first = samples[0];
        const rate = at > first.at ? Math.max(0, ((bytes - first.bytes) * 1000) / (at - first.at)) : 0;
        setProgress({ bytes: Math.max(0, bytes - baseline), rate });
      } catch {
        // Keep the last value.
      }
    };
    sample();
    const timer = window.setInterval(sample, 2000);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [active]);
  return progress;
}
