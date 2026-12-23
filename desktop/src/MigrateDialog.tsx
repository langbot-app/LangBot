import { invoke } from '@tauri-apps/api/core';
import { AlertTriangle, ArrowRightLeft, Check, Loader2, X } from 'lucide-react';
import { useEffect, useState } from 'react';
import { t } from './i18n';

const m = t.migrate;

/** One row of `lbctl list`. */
export interface LocalInstance {
  name: string;
  dir: string;
  port: number;
  status: string;
  migrated_to?: string;
}

interface Plan {
  source?: { driver?: string; core_version?: string };
  target?: { core_version?: string };
  copied?: { files?: number; bytes?: number };
  warnings?: string[];
}

function size(bytes: number): string {
  if (bytes >= 1 << 30) return `${(bytes / (1 << 30)).toFixed(1)} GB`;
  if (bytes >= 1 << 20) return `${(bytes / (1 << 20)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

/** Other lbctl instances on this machine; [] while loading or on error. */
export function useOtherInstances(enabled: boolean) {
  const [instances, setInstances] = useState<LocalInstance[] | null>(null);
  useEffect(() => {
    if (!enabled) return;
    invoke<LocalInstance[]>('list_instances')
      .then(setInstances)
      .catch(() => setInstances([]));
  }, [enabled]);
  return instances;
}

/**
 * Pick an instance, preview the plan (`lbctl migrate --dry-run`, only once
 * Desktop is installed), confirm, then start the "migrate" operation.
 */
export default function MigrateDialog({
  installed,
  source,
  onStart,
  onClose,
}: {
  installed: boolean;
  source: 'panel' | 'settings';
  onStart: (args: Record<string, unknown>) => void;
  onClose: () => void;
}) {
  const instances = useOtherInstances(true);
  const [picked, setPicked] = useState<string | null>(null);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [planError, setPlanError] = useState<string | null>(null);
  const [planLoading, setPlanLoading] = useState(false);

  // Preselect the first instance not migrated yet.
  useEffect(() => {
    if (instances && picked === null) {
      const first = instances.find((i) => !i.migrated_to) ?? instances[0];
      if (first) setPicked(first.dir);
    }
  }, [instances, picked]);

  useEffect(() => {
    setPlan(null);
    setPlanError(null);
    if (!picked || !installed) return;
    setPlanLoading(true);
    invoke<Plan>('migrate_plan', { from: picked })
      .then(setPlan)
      .catch((e) => setPlanError(String(e)))
      .finally(() => setPlanLoading(false));
  }, [picked, installed]);

  const start = () => {
    if (!picked) return;
    onStart({ from: picked, driver: plan?.source?.driver ?? null, source });
    onClose();
  };

  return (
    <div className="fixed inset-0 z-50 flex items-end justify-center bg-black/40 p-3 sm:items-center" onClick={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        className="flex max-h-full w-full max-w-md flex-col overflow-hidden rounded-xl border border-border bg-card shadow-lg"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2 border-b border-border px-4 py-3">
          <ArrowRightLeft className="size-4 text-primary" />
          <h2 className="flex-1 text-sm font-semibold">{m.title}</h2>
          <button type="button" onClick={onClose} className="rounded-md p-1 text-muted-foreground hover:bg-muted" title={m.cancel}>
            <X className="size-4" />
          </button>
        </div>

        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-4 py-3 text-sm">
          <p className="text-muted-foreground">{m.intro}</p>
          <ol className="flex flex-col gap-1.5 text-xs text-muted-foreground">
            {m.steps.map((step, i) => (
              <li key={step} className="flex gap-2">
                <span className="flex size-4 shrink-0 items-center justify-center rounded-full bg-muted text-[10px] font-medium text-foreground/70">
                  {i + 1}
                </span>
                {step}
              </li>
            ))}
          </ol>

          <div>
            <p className="mb-1.5 text-xs font-medium">{m.pick}</p>
            {instances === null ? (
              <p className="flex items-center gap-2 text-xs text-muted-foreground">
                <Loader2 className="size-3.5 animate-spin" />
                {m.loading}
              </p>
            ) : instances.length === 0 ? (
              <p className="text-xs text-muted-foreground">{m.none}</p>
            ) : (
              <ul className="flex flex-col gap-1.5">
                {instances.map((inst) => (
                  <li key={inst.dir}>
                    <button
                      type="button"
                      onClick={() => setPicked(inst.dir)}
                      className={`flex w-full items-center gap-2.5 rounded-lg border px-3 py-2 text-left transition ${
                        picked === inst.dir ? 'border-primary bg-primary/5' : 'border-border hover:bg-muted'
                      }`}
                    >
                      <span
                        className={`flex size-4 shrink-0 items-center justify-center rounded-full border ${
                          picked === inst.dir ? 'border-primary bg-primary text-primary-foreground' : 'border-border'
                        }`}
                      >
                        {picked === inst.dir && <Check className="size-3" strokeWidth={3} />}
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="flex items-center gap-2">
                          <span className="font-medium">{inst.name}</span>
                          <span className="text-xs text-muted-foreground">
                            {m.status[inst.status] ?? inst.status}
                            {inst.port ? ` · ${m.port} ${inst.port}` : ''}
                          </span>
                          {inst.migrated_to && (
                            <span className="rounded bg-muted px-1.5 text-[10px] text-muted-foreground">{m.migrated}</span>
                          )}
                        </span>
                        <span className="block truncate font-mono text-[11px] text-muted-foreground" title={inst.dir}>
                          {inst.dir}
                        </span>
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          {picked && !installed && (
            <p className="rounded-lg bg-muted px-3 py-2 text-xs leading-relaxed text-muted-foreground">{m.installFirst}</p>
          )}
          {picked && installed && (
            <div className="rounded-lg bg-muted px-3 py-2 text-xs leading-relaxed">
              {planLoading ? (
                <span className="flex items-center gap-2 text-muted-foreground">
                  <Loader2 className="size-3.5 animate-spin" />
                  {m.planLoading}
                </span>
              ) : planError ? (
                <span className="text-destructive">{planError}</span>
              ) : plan ? (
                <span className="flex flex-col gap-0.5 text-muted-foreground">
                  {plan.source?.driver && <span>{m.planDriver(plan.source.driver)}</span>}
                  {plan.source?.core_version && plan.target?.core_version && (
                    <span>{m.planVersion(plan.source.core_version, plan.target.core_version)}</span>
                  )}
                  {plan.copied?.files !== undefined && (
                    <span>{m.planFiles(plan.copied.files, size(plan.copied.bytes ?? 0))}</span>
                  )}
                  {(plan.warnings ?? []).map((w) => (
                    <span key={w} className="text-amber-700 dark:text-amber-400">
                      {w}
                    </span>
                  ))}
                </span>
              ) : null}
            </div>
          )}
          {picked && installed && (
            <p className="flex gap-2 text-xs leading-relaxed text-amber-700 dark:text-amber-400">
              <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
              {m.replaceWarn}
            </p>
          )}
        </div>

        <div className="flex justify-end gap-2 border-t border-border px-4 py-3">
          <button type="button" onClick={onClose} className="h-8 rounded-lg px-3 text-xs font-medium text-muted-foreground hover:bg-muted">
            {m.cancel}
          </button>
          <button
            type="button"
            disabled={!picked || (installed && (planLoading || !!planError))}
            onClick={start}
            className="h-8 rounded-lg bg-primary px-3 text-xs font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
          >
            {m.confirm}
          </button>
        </div>
      </div>
    </div>
  );
}
