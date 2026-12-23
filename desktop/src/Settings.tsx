import { invoke } from '@tauri-apps/api/core';
import { AlertTriangle, ArrowLeft, ArrowRightLeft, Check, FileCog, FolderOpen, Loader2, Plus, RefreshCw, Trash2 } from 'lucide-react';
import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { LANGUAGES, setLanguage, setTheme, t, useLanguage, useTheme, type Language, type Theme } from './i18n';
import type { UpdatesInfo } from './Updates';
import type { Status } from './useDesktop';

const s = t.settings;

interface EnvVar {
  name: string;
  value: string;
}

interface RuntimeSettings {
  values: Record<string, unknown>;
  config_exists: boolean;
  config_path: string;
  env: EnvVar[];
  pass_system_proxy: boolean;
  system_proxy: { http: string | null; https: string | null; socks: string | null; bypass: string[] };
  port: number | null;
  endpoint: string | null;
  version: string | null;
  instance_dir: string;
}

type BoxMode = 'host' | 'docker' | 'off' | 'other';

/** The form state; mirrors the config keys the backend lets us change. */
interface Form {
  proxyHttp: string;
  proxyHttps: string;
  webhookPrefix: string;
  githubMirror: boolean;
  toolTimeout: string;
  box: BoxMode;
  boxBackend: string;
  env: EnvVar[];
  passSystemProxy: boolean;
}

function str(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value);
}

function toForm(settings: RuntimeSettings): Form {
  const v = settings.values;
  const enabled = v['box.enabled'] !== false;
  const backend = str(v['box.backend']) || 'local';
  return {
    proxyHttp: str(v['proxy.http']),
    proxyHttps: str(v['proxy.https']),
    webhookPrefix: str(v['api.webhook_prefix']),
    githubMirror: v['plugin.github_mirror.enabled'] !== false,
    toolTimeout: str(v['plugin.tool_call_timeout_seconds'] ?? 180),
    box: !enabled ? 'off' : backend === 'host' ? 'host' : backend === 'docker' ? 'docker' : 'other',
    boxBackend: backend,
    env: settings.env.map((e) => ({ ...e })),
    passSystemProxy: settings.pass_system_proxy,
  };
}

/** config.yaml changes between the loaded form and the edited one. */
function diff(before: Form, after: Form): { key: string; value: unknown }[] {
  const changes: { key: string; value: unknown }[] = [];
  const text = (key: string, a: string, b: string) => {
    if (a !== b) changes.push({ key, value: b.trim() });
  };
  text('proxy.http', before.proxyHttp, after.proxyHttp);
  text('proxy.https', before.proxyHttps, after.proxyHttps);
  text('api.webhook_prefix', before.webhookPrefix, after.webhookPrefix);
  if (before.githubMirror !== after.githubMirror)
    changes.push({ key: 'plugin.github_mirror.enabled', value: after.githubMirror });
  if (before.toolTimeout !== after.toolTimeout) {
    const seconds = Number(after.toolTimeout);
    if (Number.isFinite(seconds) && seconds > 0)
      changes.push({ key: 'plugin.tool_call_timeout_seconds', value: seconds });
  }
  if (before.box !== after.box && after.box !== 'other') {
    changes.push({ key: 'box.enabled', value: after.box !== 'off' });
    if (after.box !== 'off') changes.push({ key: 'box.backend', value: after.box });
  }
  return changes;
}

function envKey(env: EnvVar[]) {
  return JSON.stringify(env.filter((e) => e.name.trim()).map((e) => [e.name.trim(), e.value]));
}

export default function Settings({
  status,
  updates,
  updating,
  onCheckUpdates,
  onUpdateApp,
  onUpgradeCore,
  onDownloadPage,
  onBack,
  onMigrate,
}: {
  status: Status;
  updates: UpdatesInfo | null;
  /** A launcher update is downloading or installing. */
  updating: boolean;
  onCheckUpdates: () => Promise<void>;
  onUpdateApp: () => void;
  onUpgradeCore: () => void;
  onDownloadPage: () => void;
  onBack: () => void;
  onMigrate: () => void;
}) {
  const [settings, setSettings] = useState<RuntimeSettings | null>(null);
  const [initial, setInitial] = useState<Form | null>(null);
  const [form, setForm] = useState<Form | null>(null);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string; warnings?: string[] } | null>(null);

  const load = useCallback(async () => {
    const next = await invoke<RuntimeSettings>('get_settings');
    setSettings(next);
    const f = toForm(next);
    setInitial(f);
    setForm(f);
  }, []);

  useEffect(() => {
    load().catch((e) => setNotice({ kind: 'error', text: String(e) }));
  }, [load]);

  const changes = useMemo(() => (initial && form ? diff(initial, form) : []), [initial, form]);
  const envChanged = !!initial && !!form && envKey(initial.env) !== envKey(form.env);
  const proxyChanged = !!initial && !!form && initial.passSystemProxy !== form.passSystemProxy;
  const dirty = changes.length > 0 || envChanged || proxyChanged;
  const running = status.phase === 'running';
  const installed = status.phase !== 'not_installed';
  const busy = !['running', 'stopped'].includes(status.phase);

  const set = <K extends keyof Form>(key: K, value: Form[K]) => setForm((f) => (f ? { ...f, [key]: value } : f));

  const save = async () => {
    if (!form) return;
    setSaving(true);
    setNotice(null);
    try {
      const result = await invoke<{ warnings: string[]; restarted: boolean }>('save_settings', {
        changes,
        env: form.env,
        passSystemProxy: proxyChanged ? form.passSystemProxy : null,
        restart: true,
      });
      await load();
      setNotice({
        kind: 'ok',
        text: result.restarted ? s.savedRestarted : running ? s.saved : s.savedNextStart,
        warnings: result.warnings,
      });
    } catch (e) {
      setNotice({ kind: 'error', text: String(e) });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="flex h-full flex-col">
      <header className="flex items-center gap-2 px-3 pt-4 pb-3">
        <button
          type="button"
          onClick={onBack}
          className="inline-flex size-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
          title={s.back}
        >
          <ArrowLeft className="size-4" />
        </button>
        <h1 className="text-[15px] font-semibold">{s.title}</h1>
      </header>

      <main className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-5 pb-4 [&>*]:shrink-0">
        <AppearanceSection />
        {updates && (
          <UpdatesSection
            info={updates}
            busy={busy || updating}
            onCheck={onCheckUpdates}
            onUpdateApp={onUpdateApp}
            onUpgradeCore={onUpgradeCore}
            onDownloadPage={onDownloadPage}
          />
        )}
        {!installed ? (
          <Section>
            <p className="text-sm text-muted-foreground">{s.notInstalled}</p>
          </Section>
        ) : !settings || !form ? (
          <Section>
            <Loader2 className="size-4 animate-spin text-muted-foreground" />
          </Section>
        ) : (
          <>
            <fieldset disabled={saving} className="contents">
              <Section title={s.systemProxyTitle}>
                <Toggle
                  label={s.systemProxy}
                  hint={s.systemProxyHint}
                  checked={form.passSystemProxy}
                  onChange={(v) => set('passSystemProxy', v)}
                />
                <p className="rounded-md bg-muted px-2.5 py-1.5 font-mono text-[11px] break-all text-muted-foreground">
                  {(() => {
                    const p = settings.system_proxy;
                    const shown = [p.https ?? p.http, p.socks].filter(Boolean);
                    return shown.length ? `${s.systemProxyDetected} ${shown.join(' · ')}` : s.systemProxyNone;
                  })()}
                </p>
              </Section>
            </fieldset>

            {!settings.config_exists && (
              <div className="flex gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-xs leading-relaxed">
                <AlertTriangle className="size-4 shrink-0 text-amber-600" />
                {s.noConfig}
              </div>
            )}

            <fieldset disabled={!settings.config_exists || saving} className="contents">
              <Section title={s.networkTitle}>
                <Field label={s.proxyHttp}>
                  <TextInput value={form.proxyHttp} onChange={(v) => set('proxyHttp', v)} placeholder="http://127.0.0.1:7890" />
                </Field>
                <Field label={s.proxyHttps} hint={s.proxyHint}>
                  <TextInput value={form.proxyHttps} onChange={(v) => set('proxyHttps', v)} placeholder="http://127.0.0.1:7890" />
                </Field>
                <Field label={s.webhookPrefix} hint={s.webhookHint}>
                  <TextInput
                    value={form.webhookPrefix}
                    onChange={(v) => set('webhookPrefix', v)}
                    placeholder={settings.endpoint ?? 'http://127.0.0.1:5300'}
                  />
                </Field>
                <Toggle
                  label={s.githubMirror}
                  hint={s.githubMirrorHint}
                  checked={form.githubMirror}
                  onChange={(v) => set('githubMirror', v)}
                />
              </Section>

              <Section title={s.boxTitle} hint={s.boxHint}>
                <Segmented
                  value={form.box}
                  options={[
                    { value: 'host', label: s.boxHost },
                    { value: 'docker', label: s.boxDocker },
                    { value: 'off', label: s.boxOff },
                  ]}
                  onChange={(v) => set('box', v as BoxMode)}
                />
                {form.box === 'other' && (
                  <p className="text-xs text-muted-foreground">box.backend: {form.boxBackend}</p>
                )}
                <p
                  className={`text-xs leading-relaxed ${form.box === 'host' ? 'text-amber-700 dark:text-amber-400' : 'text-muted-foreground'}`}
                >
                  {form.box === 'host' ? s.boxHostWarn : form.box === 'docker' ? s.boxDockerWarn : form.box === 'off' ? s.boxOffWarn : ''}
                </p>
              </Section>

              <Section title={s.pluginTitle}>
                <Field label={s.toolTimeout}>
                  <TextInput
                    value={form.toolTimeout}
                    onChange={(v) => set('toolTimeout', v.replace(/[^\d.]/g, ''))}
                    inputMode="decimal"
                    className="w-28"
                  />
                </Field>
              </Section>
            </fieldset>

            <fieldset disabled={saving} className="contents">
              <Section title={s.envTitle} hint={s.envHint}>
                <div className="flex flex-col gap-2">
                  {form.env.map((row, index) => (
                    <div key={index} className="flex items-center gap-2">
                      <TextInput
                        value={row.name}
                        placeholder={s.envName}
                        className="w-[42%] font-mono text-[12px]"
                        onChange={(v) =>
                          set(
                            'env',
                            form.env.map((e, i) => (i === index ? { ...e, name: v.toUpperCase().replace(/[^A-Z0-9_]/g, '') } : e)),
                          )
                        }
                      />
                      <TextInput
                        value={row.value}
                        placeholder={s.envValue}
                        className="min-w-0 flex-1 font-mono text-[12px]"
                        onChange={(v) => set('env', form.env.map((e, i) => (i === index ? { ...e, value: v } : e)))}
                      />
                      <button
                        type="button"
                        className="inline-flex size-8 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-destructive"
                        onClick={() => set('env', form.env.filter((_, i) => i !== index))}
                      >
                        <Trash2 className="size-4" />
                      </button>
                    </div>
                  ))}
                  <button
                    type="button"
                    className="inline-flex w-fit items-center gap-1 text-xs font-medium text-primary hover:underline"
                    onClick={() => set('env', [...form.env, { name: '', value: '' }])}
                  >
                    <Plus className="size-3.5" />
                    {s.envAdd}
                  </button>
                </div>
              </Section>
            </fieldset>

            <Section title={t.migrate.sectionTitle} hint={t.migrate.sectionHint}>
              <div>
                <SmallButton onClick={onMigrate} disabled={busy}>
                  <ArrowRightLeft className="size-3.5" />
                  {t.migrate.open}
                </SmallButton>
              </div>
            </Section>

            <TelemetrySection />

            <Section title={s.fileTitle} hint={s.fileHint}>
              <div className="flex flex-wrap gap-2">
                <SmallButton onClick={() => invoke('open_config_file').catch((e) => setNotice({ kind: 'error', text: String(e) }))}>
                  <FileCog className="size-3.5" />
                  {s.openConfig}
                </SmallButton>
                <SmallButton onClick={() => invoke('open_folder', { kind: 'data' })}>
                  <FolderOpen className="size-3.5" />
                  {s.openData}
                </SmallButton>
              </div>
            </Section>

            <Section title={s.readonlyTitle}>
              <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5 text-xs">
                <dt className="text-muted-foreground">{s.port}</dt>
                <dd className="font-mono">{settings.port ?? '—'}</dd>
                <dt className="text-muted-foreground">{s.instanceDir}</dt>
                <dd className="truncate font-mono" title={settings.instance_dir}>
                  {settings.instance_dir}
                </dd>
              </dl>
            </Section>
          </>
        )}
      </main>

      {installed && form && (
        <footer className="flex flex-col gap-2 border-t border-border px-5 py-3">
          {notice && (
            <div className={`text-xs leading-relaxed ${notice.kind === 'error' ? 'text-destructive' : 'text-emerald-700 dark:text-emerald-400'}`}>
              <span className="inline-flex items-center gap-1">
                {notice.kind === 'ok' && <Check className="size-3.5" />}
                {notice.text}
              </span>
              {notice.warnings?.map((w) => (
                <p key={w} className="mt-1 text-amber-700 dark:text-amber-400">
                  {w}
                </p>
              ))}
            </div>
          )}
          <div className="flex items-center gap-3">
            <span className="flex-1 text-xs text-muted-foreground">{dirty ? s.unsaved : ''}</span>
            <button
              type="button"
              disabled={!dirty || saving || busy}
              onClick={save}
              className="inline-flex h-9 items-center justify-center gap-2 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground shadow-xs transition hover:bg-primary/90 disabled:pointer-events-none disabled:opacity-50"
            >
              {saving && <Loader2 className="size-4 animate-spin" />}
              {saving ? s.saving : running ? s.saveRestart : s.save}
            </button>
          </div>
        </footer>
      )}
    </div>
  );
}

/** Launcher language and theme; applied immediately, stored locally. */
function AppearanceSection() {
  const language = useLanguage();
  const theme = useTheme();
  const a = t.appearance;
  return (
    <Section title={a.title}>
      <div className="flex items-center justify-between gap-3">
        <span className="text-xs font-medium">{a.language}</span>
        <select
          value={language}
          onChange={(e) => setLanguage(e.target.value as Language)}
          className="h-8 rounded-md border border-border bg-background px-2 text-[13px] outline-none focus:border-primary focus:ring-2 focus:ring-primary/20"
        >
          {LANGUAGES.map((l) => (
            <option key={l.code} value={l.code}>
              {l.label}
            </option>
          ))}
        </select>
      </div>
      <div className="flex items-center justify-between gap-3">
        <span className="text-xs font-medium">{a.theme}</span>
        <div className="w-56">
          <Segmented
            value={theme}
            options={[
              { value: 'system', label: a.themeSystem },
              { value: 'light', label: a.themeLight },
              { value: 'dark', label: a.themeDark },
            ]}
            onChange={(v) => setTheme(v as Theme)}
          />
        </div>
      </div>
    </Section>
  );
}

/** Applies immediately; it only concerns the launcher, not LangBot. */
function TelemetrySection() {
  const [on, setOn] = useState<boolean | null>(null);
  useEffect(() => {
    invoke<boolean>('get_telemetry').then(setOn).catch(() => setOn(null));
  }, []);
  if (on === null) return null;
  return (
    <Section title={s.privacyTitle}>
      <Toggle
        label={s.telemetry}
        hint={s.telemetryHint}
        checked={on}
        onChange={(v) => {
          setOn(v);
          invoke('set_telemetry', { enabled: v }).catch(() => setOn(!v));
        }}
      />
    </Section>
  );
}

/** Versions of the launcher and of LangBot, the update check and its switch. */
function UpdatesSection({
  info,
  busy,
  onCheck,
  onUpdateApp,
  onUpgradeCore,
  onDownloadPage,
}: {
  info: UpdatesInfo;
  busy: boolean;
  onCheck: () => Promise<void>;
  onUpdateApp: () => void;
  onUpgradeCore: () => void;
  onDownloadPage: () => void;
}) {
  const u = t.updates;
  const language = useLanguage();
  const [auto, setAuto] = useState(info.auto_check);
  const checkedAt = info.checked_at
    ? new Date(info.checked_at * 1000).toLocaleTimeString(language, { hour: '2-digit', minute: '2-digit' })
    : null;
  return (
    <Section title={u.title}>
      <VersionRow
        name="LangBot Desktop"
        current={info.app.current}
        latest={info.app.latest}
        available={info.app.available}
        checked={info.checked_at !== null}
        error={info.app.error}
        action={info.app.blocked ? u.downloadPage : u.update}
        onAction={info.app.blocked ? onDownloadPage : onUpdateApp}
        disabled={busy && !info.app.blocked}
        note={
          info.app.available && info.app.blocked
            ? info.app.blocked === 'read_only'
              ? u.blockedReadOnly
              : u.blockedUnsupported
            : undefined
        }
      />
      <VersionRow
        name="LangBot"
        current={info.core.current}
        latest={info.core.latest}
        available={info.core.available}
        checked={info.checked_at !== null}
        error={info.core.error}
        action={s.upgrade}
        onAction={onUpgradeCore}
        disabled={busy}
      />
      <div className="flex items-center gap-3">
        <SmallButton onClick={() => onCheck()} disabled={info.checking}>
          {info.checking ? <Loader2 className="size-3.5 animate-spin" /> : <RefreshCw className="size-3.5" />}
          {info.checking ? s.checking : s.checkUpdate}
        </SmallButton>
        {checkedAt && !info.checking && <span className="text-xs text-muted-foreground">{u.lastChecked(checkedAt)}</span>}
      </div>
      <Toggle
        label={u.autoCheck}
        hint={u.autoCheckHint}
        checked={auto}
        onChange={(v) => {
          setAuto(v);
          invoke('set_auto_check_updates', { enabled: v }).catch(() => setAuto(!v));
        }}
      />
    </Section>
  );
}

function VersionRow({
  name,
  current,
  latest,
  available,
  checked,
  error,
  action,
  onAction,
  disabled,
  note,
}: {
  name: string;
  /** null: not installed. */
  current: string | null;
  latest: string | null;
  available: boolean;
  /** A check has finished, so "up to date" can be claimed. */
  checked: boolean;
  error: string | null;
  action: string;
  onAction: () => void;
  disabled: boolean;
  note?: string;
}) {
  const u = t.updates;
  return (
    <div>
      <div className="flex min-h-8 items-center gap-3 text-sm">
        <span className="font-medium">{name}</span>
        <span className="font-mono text-[13px] text-muted-foreground">{current ?? u.notInstalled}</span>
        <span className="flex-1" />
        {available && latest ? (
          <button
            type="button"
            disabled={disabled}
            onClick={onAction}
            className="inline-flex h-8 shrink-0 items-center rounded-lg bg-primary px-3 text-xs font-medium text-primary-foreground hover:bg-primary/90 disabled:pointer-events-none disabled:opacity-50"
          >
            {action} {latest}
          </button>
        ) : error ? (
          <span className="text-xs text-destructive">{u.checkFailed}</span>
        ) : checked && current ? (
          <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
            <Check className="size-3.5 text-emerald-600 dark:text-emerald-400" />
            {s.upToDate}
          </span>
        ) : null}
      </div>
      {note && <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{note}</p>}
      {error && <p className="mt-1 text-xs leading-relaxed break-words text-destructive/80">{error}</p>}
    </div>
  );
}

function Section({ title, hint, children }: { title?: string; hint?: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 shadow-xs">
      {title && (
        <div>
          <h2 className="text-sm font-semibold">{title}</h2>
          {hint && <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground">{hint}</p>}
        </div>
      )}
      {children}
    </section>
  );
}

function Field({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <label className="flex flex-col gap-1.5">
      <span className="text-xs font-medium">{label}</span>
      {children}
      {hint && <span className="text-xs leading-relaxed text-muted-foreground">{hint}</span>}
    </label>
  );
}

function TextInput({
  value,
  onChange,
  className = '',
  ...props
}: { value: string; onChange: (v: string) => void } & Omit<React.InputHTMLAttributes<HTMLInputElement>, 'value' | 'onChange'>) {
  return (
    <input
      {...props}
      value={value}
      spellCheck={false}
      autoCapitalize="off"
      autoCorrect="off"
      onChange={(e) => onChange(e.target.value)}
      className={`h-8 rounded-md border border-border bg-background px-2.5 text-[13px] outline-none select-text placeholder:text-muted-foreground/60 focus:border-primary focus:ring-2 focus:ring-primary/20 disabled:opacity-60 ${className}`}
    />
  );
}

function Toggle({ label, hint, checked, onChange }: { label: string; hint?: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="flex items-start gap-3">
      <span className="flex-1">
        <span className="block text-xs font-medium">{label}</span>
        {hint && <span className="mt-0.5 block text-xs leading-relaxed text-muted-foreground">{hint}</span>}
      </span>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        onClick={() => onChange(!checked)}
        className={`relative mt-0.5 inline-flex h-5 w-9 shrink-0 items-center rounded-full transition disabled:opacity-60 ${checked ? 'bg-primary' : 'bg-border'}`}
      >
        <span className={`inline-block size-4 rounded-full bg-white shadow transition ${checked ? 'translate-x-4.5' : 'translate-x-0.5'}`} />
      </button>
    </label>
  );
}

function Segmented({
  value,
  options,
  onChange,
}: {
  value: string;
  options: { value: string; label: string }[];
  onChange: (v: string) => void;
}) {
  return (
    <div className="grid grid-cols-3 gap-1 rounded-lg bg-muted p-1">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          onClick={() => onChange(o.value)}
          className={`h-7 rounded-md text-xs font-medium transition disabled:opacity-60 ${
            value === o.value ? 'bg-card text-foreground shadow-xs' : 'text-muted-foreground hover:text-foreground'
          }`}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

function SmallButton({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      type="button"
      {...props}
      className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-border bg-card px-3 text-xs font-medium text-foreground/80 transition hover:bg-muted disabled:opacity-50"
    >
      {children}
    </button>
  );
}
