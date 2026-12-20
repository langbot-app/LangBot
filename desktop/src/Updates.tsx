import { invoke } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import { AlertCircle, ArrowUpCircle, CheckCircle2, X } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { getLanguage, t } from './i18n';
import { Card, LiveDetail, ProgressBar, Step, type StepState } from './ui';
import { formatBytes } from './useDesktop';

/** The download page in the UI language; the site has no page without a locale. */
export function downloadPage(): string {
  const language = getLanguage();
  const locale = language.startsWith('zh') ? 'zh' : language === 'ja' ? 'ja' : 'en';
  return `https://langbot.app/${locale}/desktop`;
}

export interface UpdatesInfo {
  app: {
    current: string;
    latest: string | null;
    available: boolean;
    /** Why this install cannot update itself in place, if it cannot. */
    blocked: 'read_only' | 'unsupported' | null;
    error: string | null;
  };
  core: { current: string | null; latest: string | null; available: boolean; error: string | null };
  /** Unix seconds of the last finished check. */
  checked_at: number | null;
  checking: boolean;
  installing: boolean;
  auto_check: boolean;
}

const APP_PHASES = ['downloading', 'verifying', 'stopping', 'installing', 'restarting'] as const;
type AppPhase = (typeof APP_PHASES)[number];

interface AppUpdateEvent {
  phase: AppPhase | 'failed';
  version: string;
  downloaded: number;
  total: number | null;
  error: string | null;
}

export interface AppUpdateProgress {
  /** Index into APP_PHASES of the step in progress (or the one that failed). */
  step: number;
  failed: boolean;
  version: string;
  downloaded: number;
  total: number | null;
  /** Bytes per second over the last few seconds of the download. */
  rate: number;
  error: string | null;
}

/** Update state from the launcher: what the last check found, plus the
 * progress of a launcher update in flight. */
export function useUpdates() {
  const [info, setInfo] = useState<UpdatesInfo | null>(null);
  const [progress, setProgress] = useState<AppUpdateProgress | null>(null);
  const samples = useRef<{ at: number; bytes: number }[]>([]);

  const check = useCallback(async (source: string) => {
    try {
      setInfo(await invoke<UpdatesInfo>('check_updates', { source }));
    } catch {
      // The result also arrives as an `updates` event.
    }
  }, []);

  useEffect(() => {
    invoke<UpdatesInfo>('get_updates').then(setInfo).catch(() => {});
    const unlisten = [
      listen<UpdatesInfo>('updates', (event) => setInfo(event.payload)),
      // The tray's "Check for updates" item.
      listen('check-updates', () => check('tray')),
      listen<AppUpdateEvent>('app-update', (event) => {
        const { phase, version, downloaded, total, error } = event.payload;
        if (phase === 'failed') {
          setProgress((p) => ({
            step: p?.step ?? 0,
            failed: true,
            version,
            downloaded: p?.downloaded ?? 0,
            total: p?.total ?? null,
            rate: 0,
            error,
          }));
          return;
        }
        const now = Date.now();
        const list = samples.current;
        list.push({ at: now, bytes: downloaded });
        while (list.length > 1 && now - list[0].at > 3000) list.shift();
        const first = list[0];
        const rate = now > first.at ? Math.max(0, ((downloaded - first.bytes) * 1000) / (now - first.at)) : 0;
        setProgress({ step: APP_PHASES.indexOf(phase), failed: false, version, downloaded, total, rate, error: null });
      }),
    ];
    return () => unlisten.forEach((p) => p.then((off) => off()));
  }, [check]);

  const installApp = useCallback(async () => {
    samples.current = [];
    const version = info?.app.latest ?? '';
    setProgress({ step: 0, failed: false, version, downloaded: 0, total: null, rate: 0, error: null });
    try {
      await invoke('install_app_update');
    } catch (error) {
      setProgress({ step: 0, failed: true, version, downloaded: 0, total: null, rate: 0, error: String(error) });
    }
  }, [info]);

  const dismissProgress = useCallback(() => setProgress(null), []);
  return { info, progress, check, installApp, dismissProgress };
}

/** "Later" hides a banner until a newer version than the dismissed one shows up. */
function useDismissed(kind: 'app' | 'core', version: string | null) {
  const key = `langbot-desktop.update-dismissed.${kind}`;
  const [dismissed, setDismissed] = useState(() => localStorage.getItem(key));
  const dismiss = () => {
    if (!version) return;
    localStorage.setItem(key, version);
    setDismissed(version);
  };
  return { hidden: !!version && dismissed === version, dismiss };
}

function isWindows() {
  return /Windows/i.test(navigator.userAgent);
}

/** "A new version is available" rows for the launcher and for LangBot. */
export function UpdateBanners({
  info,
  onUpdateApp,
  onUpgradeCore,
  onDownloadPage,
}: {
  info: UpdatesInfo;
  onUpdateApp: () => void;
  onUpgradeCore: () => void;
  onDownloadPage: () => void;
}) {
  const u = t.updates;
  const app = useDismissed('app', info.app.latest);
  const core = useDismissed('core', info.core.latest);
  const showApp = info.app.available && !!info.app.latest && !app.hidden;
  const showCore = info.core.available && !!info.core.latest && !core.hidden;
  if (!showApp && !showCore) return null;
  return (
    <>
      {showApp && (
        <Banner
          title={u.appAvailable(info.app.latest!)}
          detail={
            info.app.blocked === 'read_only'
              ? u.blockedReadOnly
              : info.app.blocked
                ? u.blockedUnsupported
                : `${u.currentVersion(info.app.current)} · ${u.appHint}`
          }
          action={info.app.blocked ? u.downloadPage : u.updateNow}
          onAction={info.app.blocked ? onDownloadPage : onUpdateApp}
          onLater={app.dismiss}
        />
      )}
      {showCore && (
        <Banner
          title={u.coreAvailable(info.core.latest!)}
          detail={`${u.currentVersion(info.core.current ?? '')} · ${u.coreHint}`}
          action={u.upgradeNow}
          onAction={onUpgradeCore}
          onLater={core.dismiss}
        />
      )}
    </>
  );
}

function Banner({
  title,
  detail,
  action,
  onAction,
  onLater,
}: {
  title: string;
  detail: string;
  action: string;
  onAction: () => void;
  onLater: () => void;
}) {
  return (
    <section className="rounded-xl border border-primary/30 bg-primary/5 p-3.5">
      <div className="flex items-start gap-2.5">
        <ArrowUpCircle className="mt-0.5 size-4 shrink-0 text-primary" />
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium">{title}</p>
          <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{detail}</p>
          <div className="mt-2.5 flex items-center gap-3">
            <button
              type="button"
              onClick={onAction}
              className="inline-flex h-8 items-center rounded-lg bg-primary px-3 text-xs font-medium text-primary-foreground shadow-xs transition hover:bg-primary/90"
            >
              {action}
            </button>
            <button type="button" onClick={onLater} className="text-xs text-muted-foreground hover:text-foreground">
              {t.updates.later}
            </button>
          </div>
        </div>
      </div>
    </section>
  );
}

/** Progress of the launcher replacing itself: download, verify, stop
 * LangBot, install, restart. */
export function AppUpdateCard({
  progress,
  onRetry,
  onClose,
  onDownloadPage,
}: {
  progress: AppUpdateProgress;
  onRetry: () => void;
  onClose: () => void;
  onDownloadPage: () => void;
}) {
  const u = t.updates;
  const { step, failed, downloaded, total } = progress;
  const fraction = total && total > 0 ? downloaded / total : null;
  return (
    <Card>
      <div className="flex items-center gap-2">
        <span className={`size-2 rounded-full ${failed ? 'bg-destructive' : 'animate-pulse bg-amber-500'}`} />
        <span className="text-sm font-semibold">{failed ? u.appFailed : u.appUpdating(progress.version)}</span>
      </div>
      <ol className="mt-4 flex flex-col gap-2.5">
        {u.appSteps.map((label, index) => {
          const state: StepState = index < step ? 'done' : index > step ? 'todo' : failed ? 'failed' : 'active';
          return (
            <Step key={label} label={label} state={state}>
              {index === 0 && state !== 'todo' && (
                <span className="mt-1.5 block">
                  {state === 'active' && <ProgressBar value={fraction} />}
                  <span className="mt-1 flex items-center gap-2 text-xs text-muted-foreground tabular-nums">
                    <span>
                      {total ? `${formatBytes(downloaded)} / ${formatBytes(total)}` : formatBytes(downloaded)}
                    </span>
                    {state === 'active' && fraction !== null && <span>{Math.round(fraction * 100)}%</span>}
                    {state === 'active' && progress.rate > 0 && <span>{formatBytes(progress.rate)}/s</span>}
                  </span>
                </span>
              )}
            </Step>
          );
        })}
      </ol>
      {!failed && step < 3 && <p className="mt-4 text-xs leading-relaxed text-muted-foreground">{u.appOnlineHint}</p>}
      {!failed && step >= 3 && (
        <p className="mt-4 text-xs leading-relaxed text-muted-foreground">
          {isWindows() ? u.installingHintWindows : u.installingHintMac}
        </p>
      )}
      {failed && (
        <div className="mt-4 rounded-lg border border-destructive/30 bg-destructive/5 p-3">
          <div className="flex items-start gap-2">
            <AlertCircle className="mt-0.5 size-4 shrink-0 text-destructive" />
            <div className="min-w-0 flex-1">
              {progress.error && (
                <p className="max-h-24 overflow-auto text-xs leading-relaxed break-words whitespace-pre-wrap text-foreground/80">
                  {progress.error}
                </p>
              )}
              <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{u.appFailedHint}</p>
              <div className="mt-2 flex gap-3 text-xs">
                <button type="button" className="font-medium text-destructive hover:underline" onClick={onRetry}>
                  {t.retry}
                </button>
                <button type="button" className="text-muted-foreground hover:text-foreground" onClick={onDownloadPage}>
                  {u.downloadPage}
                </button>
                <button type="button" className="text-muted-foreground hover:text-foreground" onClick={onClose}>
                  {u.close}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </Card>
  );
}

/**
 * `lbctl upgrade` (native) prints one ✓ line per step, always these 13 in
 * this order: resolve version, validate target, resolve deployment, check
 * prerequisites | download uv, install Python, create virtual environment,
 * install packages | stop service, back up data, save record | start service
 * | check health. The panel groups them into five stages; each entry is the
 * number of lines after which that stage is complete. Tied to the lbctl
 * release pinned in scripts/fetch-lbctl.mjs.
 */
export const UPGRADE_STAGE_ENDS = [4, 8, 11, 12, 13];
export const UPGRADE_LINES = UPGRADE_STAGE_ENDS[UPGRADE_STAGE_ENDS.length - 1];

/** Index of the stage in progress after `doneLines` ✓ lines. */
export function upgradeStage(doneLines: number): number {
  const index = UPGRADE_STAGE_ENDS.findIndex((end) => doneLines < end);
  return index === -1 ? UPGRADE_STAGE_ENDS.length : index;
}

/** The five stages of a LangBot upgrade with live detail under the active one. */
export function UpgradeSteps({
  doneLines,
  failedLine,
  live,
  fetched,
  coreLine,
}: {
  doneLines: number;
  /** Index of the lbctl step that failed, if one did. */
  failedLine: number | null;
  /** Latest lbctl output line (uv downloads, source probes). */
  live: string;
  /** "12 MB fetched · 1.2 MB/s" while packages download. */
  fetched?: string;
  /** Newest Core log line while the new version starts. */
  coreLine: string;
}) {
  const u = t.updates;
  const stage = upgradeStage(doneLines);
  const failedStage = failedLine === null ? null : upgradeStage(failedLine);
  return (
    <>
      <ol className="mt-4 flex flex-col gap-2.5">
        {u.upgradeSteps.map((label, index) => {
          const state: StepState =
            failedStage === index ? 'failed' : index < stage ? 'done' : index === stage ? 'active' : 'todo';
          return (
            <Step key={label} label={label} state={state}>
              {state === 'active' && index === 1 && <LiveDetail text={live} counter={fetched} />}
              {state === 'active' && index >= 3 && <LiveDetail text={coreLine} />}
            </Step>
          );
        })}
      </ol>
      <p className="mt-4 text-xs leading-relaxed text-muted-foreground">
        {stage < 2 ? u.upgradeOnlineHint : u.upgradeRestartHint} {u.upgradeRollbackHint}
      </p>
    </>
  );
}

/** A dismissible "updated to ..." line shown once after an update finishes. */
export function UpdatedNotice({ text, onClose }: { text: string; onClose: () => void }) {
  return (
    <section className="flex items-center gap-2 rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3.5 py-2.5 text-sm">
      <CheckCircle2 className="size-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
      <span className="min-w-0 flex-1">{text}</span>
      <button type="button" onClick={onClose} className="text-muted-foreground hover:text-foreground" title={t.updates.close}>
        <X className="size-4" />
      </button>
    </section>
  );
}
