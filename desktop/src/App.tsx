import { invoke } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import {
  AlertCircle,
  ArrowUpRight,
  Check,
  ChevronDown,
  Cloud,
  Copy,
  ExternalLink,
  FolderOpen,
  Loader2,
  Play,
  RotateCw,
  ArrowRightLeft,
  Settings2,
  Square,
} from 'lucide-react';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import logo from './assets/logo.png';
import { lbctlLanguage, t, useLanguage, useTheme } from './i18n';
import Settings from './Settings';
import MigrateDialog, { useOtherInstances } from './MigrateDialog';
import { Card, LiveDetail, PrimaryButton, Step } from './ui';
import { AppUpdateCard, downloadPage, UpdateBanners, UpdatedNotice, UpgradeSteps, useUpdates } from './Updates';
import { formatBytes, useCoreLogLine, useDesktop, useDownloadProgress, useElapsed, type Phase } from './useDesktop';

const BUSY: Phase[] = ['installing', 'starting', 'stopping', 'upgrading', 'restarting', 'configuring', 'migrating', 'updating_app'];

export default function App() {
  // Re-render everything on a language or theme switch (t reads the active
  // language), and keep the tray menu and lbctl's language in step.
  const language = useLanguage();
  useTheme();
  useEffect(() => {
    invoke('set_ui_prefs', { trayLabels: { ...t.tray }, lbctlLanguage: lbctlLanguage(language) }).catch(() => {});
  }, [language]);
  const { status, opLog, doneSteps, failedStep, opStartedAt, actionError, live, downloads, run, call } = useDesktop();
  const phase = status?.phase;
  const busy = phase ? BUSY.includes(phase) : false;
  // While Core boots (first-start health check, start, restart, upgrade)
  // lbctl is silent, so show the newest Core log line instead.
  // uv is silent while it resolves and downloads (minutes on a slow network);
  // show the bytes landing in its cache instead.
  const fetching = useDownloadProgress(
    (phase === 'installing' && doneSteps === 3) || phase === 'upgrading' || phase === 'migrating',
  );
  const fetched = fetching && fetching.bytes > 0 ? t.fetched(formatBytes(fetching.bytes), formatBytes(fetching.rate)) : undefined;
  const coreLine = useCoreLogLine(
    (phase === 'installing' && doneSteps >= 5) || phase === 'starting' || phase === 'restarting' || phase === 'upgrading' || phase === 'migrating',
  );
  const elapsed = useElapsed(opStartedAt, busy);
  const error = actionError ?? status?.last_error ?? null;
  const [view, setView] = useState<'main' | 'settings'>('main');
  const login = useDesktopLogin();
  const updates = useUpdates();
  // A launcher update in flight (not a failed one) blocks other operations.
  const appUpdating = !!updates.progress && !updates.progress.failed;
  const openDownloadPage = () => call('open_link', { url: downloadPage() });
  const upgradeCore = () => {
    setView('main');
    run('upgrade');
  };
  const updateApp = () => {
    setView('main');
    updates.installApp();
  };
  const updated = useUpdatedNotice(status?.version ?? null);

  // The tray's "Runtime settings" item asks the panel to switch views.
  useEffect(() => {
    const off = listen('open-settings', () => setView('settings'));
    return () => {
      off.then((f) => f());
    };
  }, []);

  const [migrateFrom, setMigrateFrom] = useState<'panel' | 'settings' | null>(null);
  const others = useOtherInstances(phase === 'not_installed');
  const migratable = (others ?? []).filter((i) => !i.migrated_to);
  const migrateDialog = migrateFrom && status && (
    <MigrateDialog
      installed={status.phase !== 'not_installed'}
      source={migrateFrom}
      onClose={() => setMigrateFrom(null)}
      onStart={(args) => {
        setView('main');
        run('migrate', args);
      }}
    />
  );

  if (view === 'settings' && status) {
    return (
      <>
        <Settings
          status={status}
          updates={updates.info}
          updating={appUpdating}
          onCheckUpdates={() => updates.check('settings')}
          onUpdateApp={updateApp}
          onUpgradeCore={upgradeCore}
          onDownloadPage={openDownloadPage}
          onBack={() => setView('main')}
          onMigrate={() => setMigrateFrom('settings')}
        />
        {migrateDialog}
      </>
    );
  }

  return (
    <div className="flex h-full flex-col">
      <header className="flex items-center gap-3 px-5 pt-5 pb-4">
        <img src={logo} alt="" className="size-9 rounded-[10px]" />
        <div className="flex min-w-0 flex-1 items-baseline gap-2">
          <h1 className="text-[17px] font-semibold tracking-tight">LangBot</h1>
          <span className="rounded-full bg-primary/10 px-2 py-0.5 text-[11px] font-medium text-primary">
            Desktop {t.beta}
          </span>
        </div>
        {status && <span className="text-xs text-muted-foreground">v{status.app_version}</span>}
        <button
          type="button"
          title={t.openSettings}
          onClick={() => setView('settings')}
          className="-mr-1.5 inline-flex size-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          <Settings2 className="size-4" />
        </button>
      </header>

      {/* Children must not shrink: the Cloud card is overflow-hidden, so as a
          flex item it would otherwise be squeezed (and clipped) instead of the
          panel scrolling when the log is expanded. */}
      <main className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-5 pb-4 [&>*]:shrink-0">
        {updates.progress && (
          <AppUpdateCard
            progress={updates.progress}
            onRetry={updateApp}
            onClose={updates.dismissProgress}
            onDownloadPage={openDownloadPage}
          />
        )}
        {updated.app && <UpdatedNotice text={t.updates.appUpdated(updated.app)} onClose={updated.closeApp} />}
        {updated.core && <UpdatedNotice text={t.updates.coreUpdated(updated.core)} onClose={updated.closeCore} />}

        {!status ? (
          <Card>
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" />
            </div>
          </Card>
        ) : phase === 'not_installed' ? (
          <Card>
            <h2 className="text-base font-semibold">{t.welcomeTitle}</h2>
            <p className="mt-1.5 text-sm leading-relaxed text-muted-foreground">{t.welcomeBody}</p>
            <PrimaryButton className="mt-4 w-full" onClick={() => run('install')}>
              <Play className="size-4" />
              {t.install}
            </PrimaryButton>
            <p className="mt-3 truncate text-xs text-muted-foreground" title={status.instance_dir}>
              {t.installHint}{status.instance_dir}
            </p>
            {migratable.length > 0 && (
              <div className="mt-4 rounded-lg border border-primary/25 bg-primary/5 p-3">
                <p className="text-sm font-medium">{t.migrate.found(migratable.length)}</p>
                <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{t.migrate.foundHint}</p>
                <button
                  type="button"
                  onClick={() => setMigrateFrom('panel')}
                  className="mt-2.5 inline-flex h-8 items-center gap-1.5 rounded-lg border border-primary/30 bg-card px-3 text-xs font-medium text-primary hover:bg-primary/10"
                >
                  <ArrowRightLeft className="size-3.5" />
                  {t.migrate.open}
                </button>
              </div>
            )}
          </Card>
        ) : phase === 'migrating' ? (
          <Card>
            <StatusLine phase="migrating" extra={opStartedAt ? t.elapsed(elapsed) : undefined} />
            <p className="mt-1.5 text-sm text-muted-foreground">{t.migrate.steps[2]}</p>
            <div className="mt-2">
              <LiveDetail text={coreLine || live} counter={fetched} />
            </div>
            <LogPanel lines={opLog} defaultOpen />
          </Card>
        ) : phase === 'upgrading' ? (
          <Card>
            <StatusLine phase="upgrading" extra={opStartedAt ? t.elapsed(elapsed) : undefined} />
            {status.version && updates.info?.core.latest && updates.info.core.latest !== status.version && (
              <p className="mt-1.5 font-mono text-[13px] text-muted-foreground">
                {status.version} → {updates.info.core.latest}
              </p>
            )}
            <UpgradeSteps doneLines={doneSteps} failedLine={failedStep} live={live} fetched={fetched} coreLine={coreLine} />
            <LogPanel lines={opLog} fileTail={doneSteps >= 11} />
          </Card>
        ) : phase === 'updating_app' ? null : phase === 'installing' ? (
          <Card>
            <StatusLine phase="installing" extra={opStartedAt ? t.elapsed(elapsed) : undefined} />
            <ol className="mt-4 flex flex-col gap-2.5">
              {t.steps.map((label, index) => {
                const state =
                  failedStep === index ? 'failed' : index < doneSteps ? 'done' : index === doneSteps ? 'active' : 'todo';
                return (
                  <Step key={label} label={label} state={state}>
                    {state === 'active' && (
                      <LiveDetail
                        text={index >= 5 ? coreLine : live}
                        counter={
                          index === 3
                            ? [fetched, downloads.started > 0 ? t.downloadCounter(downloads.done, downloads.started) : undefined]
                                .filter(Boolean)
                                .join(' · ') || undefined
                            : undefined
                        }
                      />
                    )}
                  </Step>
                );
              })}
            </ol>
            {doneSteps === 3 && elapsed > 45 && (
              <p className="mt-4 text-xs leading-relaxed text-muted-foreground">{t.slowDownloadHint}</p>
            )}
            {doneSteps >= 4 && <p className="mt-4 text-xs leading-relaxed text-muted-foreground">{t.slowHint}</p>}
            {/* Open by default: the dependency step can take many minutes on a
                slow network, and the scrolling uv output shows it is moving. */}
            <LogPanel lines={opLog} fileTail={doneSteps >= 5} defaultOpen />
          </Card>
        ) : (
          <Card>
            <StatusLine
              phase={phase!}
              extra={busy && opStartedAt ? t.elapsed(elapsed) : status.version ?? undefined}
            />
            <p className="mt-1.5 text-sm text-muted-foreground">
              {phase === 'running'
                ? t.runningBody
                : phase === 'stopped'
                  ? t.stoppedBody
                  : phase === 'starting'
                    ? t.startingBody
                    : ''}
            </p>
            {phase === 'starting' && elapsed > 30 && (
              <p className="mt-2 text-xs leading-relaxed text-muted-foreground">{t.slowHint}</p>
            )}
            {busy && coreLine && (
              <div className="mt-2">
                <LiveDetail text={coreLine} />
              </div>
            )}

            {phase === 'running' && status.endpoint && <Address url={status.endpoint} />}

            <div className="mt-4 flex gap-2">
              {phase === 'running' ? (
                <>
                  <PrimaryButton className="flex-1" onClick={() => call('open_dashboard')}>
                    {t.open}
                  </PrimaryButton>
                  <IconButton title={t.openBrowser} onClick={() => call('open_in_browser')}>
                    <ExternalLink className="size-4" />
                  </IconButton>
                  <IconButton title={t.restart} disabled={appUpdating} onClick={() => run('restart')}>
                    <RotateCw className="size-4" />
                  </IconButton>
                  <IconButton title={t.stop} disabled={appUpdating} onClick={() => run('stop')}>
                    <Square className="size-4" />
                  </IconButton>
                </>
              ) : phase === 'stopped' ? (
                <PrimaryButton className="flex-1" disabled={appUpdating} onClick={() => run('start')}>
                  <Play className="size-4" />
                  {t.start}
                </PrimaryButton>
              ) : (
                <PrimaryButton className="flex-1" disabled>
                  <Loader2 className="size-4 animate-spin" />
                  {t.phase[phase!]}
                </PrimaryButton>
              )}
            </div>
            <LogPanel lines={opLog} fileTail />
          </Card>
        )}

        {status && updates.info && !updates.progress && !busy && (
          <UpdateBanners
            info={updates.info}
            onUpdateApp={updateApp}
            onUpgradeCore={upgradeCore}
            onDownloadPage={openDownloadPage}
          />
        )}

        {login?.phase === 'waiting' && (
          <section className="rounded-xl border border-primary/30 bg-primary/5 p-3.5">
            <div className="flex items-start gap-2">
              <Loader2 className="mt-0.5 size-4 shrink-0 animate-spin text-primary" />
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium">{t.loginWaitingTitle}</p>
                <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{t.loginWaitingBody}</p>
                <button
                  type="button"
                  className="mt-2 text-xs text-muted-foreground hover:text-foreground"
                  onClick={() => call('cancel_login')}
                >
                  {t.cancel}
                </button>
              </div>
            </div>
          </section>
        )}
        {login?.phase === 'failed' && login.error && (
          <section className="rounded-xl border border-destructive/30 bg-destructive/5 p-3.5">
            <div className="flex items-start gap-2">
              <AlertCircle className="mt-0.5 size-4 shrink-0 text-destructive" />
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium text-destructive">{t.loginFailedTitle}</p>
                <p className="mt-1 text-xs leading-relaxed break-words text-foreground/80">{login.error}</p>
              </div>
            </div>
          </section>
        )}

        {error && !busy && (
          <ErrorBanner
            message={error}
            onRetry={phase === 'not_installed' ? () => run('install') : phase === 'stopped' ? () => run('start') : undefined}
            onLogs={() => call('open_folder', { kind: 'logs' })}
          />
        )}

        <CloudCard onClick={() => call('open_cloud')} />
      </main>

      <footer className="flex items-center gap-4 border-t border-border px-5 py-3 text-xs text-muted-foreground">
        <FooterLink onClick={() => call('open_folder', { kind: 'logs' })}>
          <FolderOpen className="size-3.5" />
          {t.logsFolder}
        </FooterLink>
        <FooterLink onClick={() => call('open_folder', { kind: 'data' })}>
          <FolderOpen className="size-3.5" />
          {t.dataFolder}
        </FooterLink>
        <span className="flex-1" />
        <FooterLink onClick={() => call('open_link', { url: 'https://docs.langbot.app' })}>{t.footerDocs}</FooterLink>
        <FooterLink onClick={() => call('open_link', { url: 'https://space.langbot.app?utm_source=langbot_desktop&utm_medium=app&utm_campaign=signup&utm_content=footer_market' })}>{t.footerMarket}</FooterLink>
      </footer>
      {migrateDialog}
    </div>
  );
}

function StatusLine({ phase, extra }: { phase: Phase; extra?: string }) {
  const color =
    phase === 'running'
      ? 'bg-emerald-500'
      : phase === 'stopped'
        ? 'bg-zinc-400'
        : phase === 'not_installed'
          ? 'bg-zinc-300'
          : 'bg-amber-500 animate-pulse';
  return (
    <div className="flex items-center gap-2">
      <span className={`size-2 rounded-full ${color}`} />
      <span className="text-sm font-semibold">{t.phase[phase]}</span>
      {extra && <span className="ml-auto text-xs text-muted-foreground tabular-nums">{extra}</span>}
    </div>
  );
}

function Address({ url }: { url: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="mt-3 flex items-center gap-2 rounded-lg bg-muted px-3 py-2 text-sm">
      <span className="text-muted-foreground">{t.address}</span>
      <span className="min-w-0 flex-1 truncate font-mono text-[13px]">{url}</span>
      <button
        type="button"
        className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
        onClick={() => {
          navigator.clipboard.writeText(url).then(() => {
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1500);
          });
        }}
      >
        {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
        {copied ? t.copied : t.copy}
      </button>
    </div>
  );
}

/** Collapsible log: lbctl step output, plus the Core log tail when asked. */
function LogPanel({
  lines,
  fileTail = false,
  defaultOpen = false,
}: {
  lines: string[];
  fileTail?: boolean;
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const [tail, setTail] = useState('');
  const pre = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    if (!open || !fileTail) return;
    const load = () => invoke<string>('log_tail', { lines: 120 }).then(setTail).catch(() => {});
    load();
    const timer = window.setInterval(load, 2000);
    return () => window.clearInterval(timer);
  }, [open, fileTail]);
  // lbctl pads step lines into columns ("  ✓ Download uv          9.8s"); in a
  // narrow panel the padding wraps the duration onto its own line.
  const steps = lines.map((line) => line.replace(/(\S)\s{2,}/g, '$1  '));
  const text = [steps.join('\n'), tail].filter(Boolean).join('\n');
  // Follow new output unless the user scrolled up to read.
  useEffect(() => {
    const el = pre.current;
    if (el && follow.current) el.scrollTop = el.scrollHeight;
  }, [text, open]);
  return (
    <div className="mt-4">
      <button
        type="button"
        className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
        onClick={() => setOpen((v) => !v)}
      >
        <ChevronDown className={`size-3.5 transition-transform ${open ? '' : '-rotate-90'}`} />
        {open ? t.hideLogs : t.showLogs}
      </button>
      {open && (
        <pre
          ref={pre}
          onScroll={(e) => {
            const el = e.currentTarget;
            follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
          }}
          className="mt-2 max-h-48 overflow-auto rounded-lg bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-zinc-200">
          {text || '…'}
        </pre>
      )}
    </div>
  );
}

function ErrorBanner({ message, onRetry, onLogs }: { message: string; onRetry?: () => void; onLogs: () => void }) {
  return (
    <section className="rounded-xl border border-destructive/30 bg-destructive/5 p-3.5">
      <div className="flex items-start gap-2">
        <AlertCircle className="mt-0.5 size-4 shrink-0 text-destructive" />
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium text-destructive">{t.errorTitle}</p>
          <p className="mt-1 max-h-24 overflow-auto text-xs leading-relaxed break-words whitespace-pre-wrap text-foreground/80">
            {message}
          </p>
          <div className="mt-2 flex gap-3 text-xs">
            {onRetry && (
              <button type="button" className="font-medium text-destructive hover:underline" onClick={onRetry}>
                {t.retry}
              </button>
            )}
            <button type="button" className="text-muted-foreground hover:text-foreground" onClick={onLogs}>
              {t.logsFolder}
            </button>
          </div>
        </div>
      </div>
    </section>
  );
}

function CloudCard({ onClick }: { onClick: () => void }) {
  return (
    <section className="relative overflow-hidden rounded-xl bg-gradient-to-br from-[#2f6fdb] to-[#4a93e6] p-4 text-white shadow-sm">
      <Cloud className="pointer-events-none absolute -top-3 -right-3 size-24 text-white/10" strokeWidth={1.5} />
      <h2 className="relative text-[15px] font-semibold">{t.cloudTitle}</h2>
      <p className="relative mt-1.5 text-[13px] leading-relaxed text-white/85">{t.cloudBody}</p>
      <button
        type="button"
        onClick={onClick}
        className="relative mt-3 inline-flex items-center gap-1.5 rounded-lg bg-white px-3.5 py-2 text-sm font-semibold text-[#2f6fdb] shadow-sm transition hover:bg-white/90"
      >
        {t.cloudCta}
        <ArrowUpRight className="size-4" />
      </button>
    </section>
  );
}

function IconButton({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      type="button"
      className="inline-flex size-9 items-center justify-center rounded-lg border border-border bg-card text-foreground/80 transition hover:bg-muted disabled:pointer-events-none disabled:opacity-50"
      {...props}
    >
      {children}
    </button>
  );
}

function FooterLink({ children, onClick }: { children: ReactNode; onClick: () => void }) {
  return (
    <button type="button" className="flex items-center gap-1 hover:text-foreground" onClick={onClick}>
      {children}
    </button>
  );
}

type LoginEvent = { phase: 'waiting' | 'done' | 'failed' | 'cancelled'; error: string | null };

/** Browser sign-in progress reported by the launcher (`desktop-login`). */
function useDesktopLogin(): LoginEvent | null {
  const [state, setState] = useState<LoginEvent | null>(null);
  useEffect(() => {
    const off = listen<LoginEvent>('desktop-login', (event) => setState(event.payload));
    return () => {
      off.then((f) => f());
    };
  }, []);
  return state;
}

/**
 * "Updated to ..." notices: the launcher's when this launch follows a
 * launcher update, LangBot's when an upgrade just finished.
 */
function useUpdatedNotice(coreVersion: string | null) {
  const [app, setApp] = useState<string | null>(null);
  const [coreDone, setCoreDone] = useState(false);
  useEffect(() => {
    // The launcher reports the version it was updated from; the notice names
    // the version running now.
    Promise.all([invoke<string | null>('updated_from'), invoke<{ app_version: string }>('status')])
      .then(([from, status]) => {
        const key = 'langbot-desktop.update-noticed';
        if (from && localStorage.getItem(key) !== status.app_version) {
          localStorage.setItem(key, status.app_version);
          setApp(status.app_version);
        }
      })
      .catch(() => {});
    const off = listen<{ op: string; ok: boolean }>('op-finished', (event) => {
      if (event.payload.op === 'upgrade') setCoreDone(event.payload.ok);
    });
    return () => {
      off.then((f) => f());
    };
  }, []);
  return {
    app,
    core: coreDone ? coreVersion : null,
    closeApp: () => setApp(null),
    closeCore: () => setCoreDone(false),
  };
}
