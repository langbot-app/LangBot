import * as React from 'react';
import { cn } from '@/lib/utils';

/**
 * Shared layout primitives for the settings-dialog panels.
 *
 * Every section renders under the dialog's unified header, so the panels
 * themselves should share the same vertical rhythm: an optional top toolbar
 * (meta on the left, primary action on the right) followed by a scrollable
 * body with consistent padding. Keeping these in one place is what makes the
 * tabs feel like one cohesive surface instead of four separately-styled views.
 */

export function PanelToolbar({
  className,
  children,
}: {
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <div
      className={cn(
        'flex shrink-0 flex-wrap items-center justify-between gap-2 border-b px-3 py-3 sm:gap-3 sm:px-6',
        className,
      )}
    >
      {children}
    </div>
  );
}

export function PanelBody({
  className,
  children,
}: {
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <div
      className={cn(
        'min-h-0 flex-1 overflow-auto px-3 py-4 sm:px-6 sm:py-5',
        className,
      )}
    >
      {children}
    </div>
  );
}

/**
 * A titled group of settings in one bordered card; rows inside are divided.
 * Every settings panel builds on this and {@link SettingRow}, so all of them
 * read the same way: what it is on the left, how to change it on the right.
 */
export function SettingsGroup({
  title,
  description,
  actions,
  className,
  children,
  ...props
}: {
  title?: React.ReactNode;
  description?: React.ReactNode;
  actions?: React.ReactNode;
  className?: string;
  children: React.ReactNode;
} & Omit<React.ComponentProps<'section'>, 'title'>) {
  return (
    <section className={cn('space-y-2', className)} {...props}>
      {(title || actions) && (
        <div className="flex flex-col gap-2 px-1 sm:flex-row sm:items-end sm:justify-between sm:gap-4">
          <div className="min-w-0 flex-1 space-y-0.5">
            {title && <h3 className="text-sm font-semibold">{title}</h3>}
            {description && (
              <p className="text-xs text-muted-foreground">{description}</p>
            )}
          </div>
          {actions && (
            <div className="flex shrink-0 items-center gap-2">{actions}</div>
          )}
        </div>
      )}
      <div className="divide-y rounded-lg border bg-card">{children}</div>
    </section>
  );
}

/** One setting: label and help on the left, its control on the right (stacked on phones). */
export function SettingRow({
  label,
  description,
  labelId,
  className,
  children,
}: {
  label: React.ReactNode;
  description?: React.ReactNode;
  /** Id of the label, for `aria-labelledby` on the control. */
  labelId?: string;
  className?: string;
  children?: React.ReactNode;
}) {
  return (
    <div
      className={cn(
        'flex flex-col gap-3 px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between sm:gap-6',
        className,
      )}
    >
      <div className="min-w-0 flex-1 space-y-0.5">
        <p id={labelId} className="text-sm font-medium">
          {label}
        </p>
        {description && (
          <div className="text-xs leading-relaxed text-muted-foreground">
            {description}
          </div>
        )}
      </div>
      {children && (
        <div className="flex shrink-0 flex-wrap items-center gap-2 sm:max-w-[60%] sm:justify-end">
          {children}
        </div>
      )}
    </div>
  );
}

/** What an empty list in a {@link SettingsGroup} says. */
export function SettingsEmpty({
  icon,
  children,
  className,
}: {
  icon?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        'flex flex-col items-center gap-2 px-4 py-8 text-center text-sm text-muted-foreground [&_svg]:size-5 [&_svg]:opacity-60',
        className,
      )}
    >
      {icon}
      <div>{children}</div>
    </div>
  );
}

/** Class for an `Item` listed inside a {@link SettingsGroup}: the card draws the borders. */
export const SETTINGS_ITEM_CLASS = 'rounded-none border-0 px-4';

/** A loading state for a whole panel. */
export function PanelLoading() {
  return (
    <div className="flex flex-1 items-center justify-center py-12">
      <span className="size-6 animate-spin rounded-full border-2 border-muted border-t-foreground/60" />
    </div>
  );
}
