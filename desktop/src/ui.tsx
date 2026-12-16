import { Check, Circle, Loader2, X } from 'lucide-react';
import type { ReactNode } from 'react';

/** Building blocks shared by the main panel and the update views. */

export function Card({ children }: { children: ReactNode }) {
  return <section className="rounded-xl border border-border bg-card p-4 shadow-xs">{children}</section>;
}

export type StepState = 'done' | 'active' | 'todo' | 'failed';

export function Step({ label, state, children }: { label: string; state: StepState; children?: ReactNode }) {
  return (
    <li className="flex gap-2.5 text-sm">
      <span className="mt-0.5 shrink-0">
        {state === 'done' ? (
          <span className="flex size-4 items-center justify-center rounded-full bg-emerald-500 text-white">
            <Check className="size-3" strokeWidth={3} />
          </span>
        ) : state === 'active' ? (
          <Loader2 className="size-4 animate-spin text-primary" />
        ) : state === 'failed' ? (
          <span className="flex size-4 items-center justify-center rounded-full bg-destructive text-white">
            <X className="size-3" strokeWidth={3} />
          </span>
        ) : (
          <Circle className="size-4 text-border" />
        )}
      </span>
      <span className="min-w-0 flex-1">
        <span className={state === 'todo' ? 'text-muted-foreground' : state === 'active' ? 'font-medium' : ''}>{label}</span>
        {children}
      </span>
    </li>
  );
}

/** One live progress line (uv download / Core log) under the active step. */
export function LiveDetail({ text, counter }: { text: string; counter?: string }) {
  if (!text && !counter) return null;
  return (
    <span className="mt-1 flex min-w-0 items-center gap-2 text-xs text-muted-foreground">
      {counter && <span className="shrink-0 rounded bg-primary/10 px-1.5 py-0.5 font-medium text-primary tabular-nums">{counter}</span>}
      {text && (
        <span className="min-w-0 truncate font-mono text-[11px]" title={text}>
          {text}
        </span>
      )}
    </span>
  );
}

/** A progress bar; `value` is 0–1, or null while the total is unknown. */
export function ProgressBar({ value }: { value: number | null }) {
  const percent = value === null ? null : Math.round(Math.min(1, Math.max(0, value)) * 100);
  return (
    <span
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={percent ?? undefined}
      className="block h-1.5 w-full overflow-hidden rounded-full bg-muted"
    >
      {percent === null ? (
        <span className="block h-full w-1/3 animate-pulse rounded-full bg-primary/60" />
      ) : (
        <span className="block h-full rounded-full bg-primary transition-[width] duration-200" style={{ width: `${percent}%` }} />
      )}
    </span>
  );
}

export function PrimaryButton({ children, className = '', ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      type="button"
      className={`inline-flex h-9 items-center justify-center gap-2 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground shadow-xs transition hover:bg-primary/90 disabled:pointer-events-none disabled:opacity-60 ${className}`}
      {...props}
    >
      {children}
    </button>
  );
}
