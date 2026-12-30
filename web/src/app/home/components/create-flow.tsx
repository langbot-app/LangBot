import { type ReactNode, useId, useRef, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, Check, ChevronRight } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

/** One decision at a time. The parent owns all form values and validation. */
export function CreateFlow({
  steps,
  step,
  title,
  description,
  children,
  onBack,
  onCancel,
  actions,
  aside,
  className,
  compact = false,
}: {
  steps: string[];
  step: number;
  title: string;
  description?: ReactNode;
  children: ReactNode;
  onBack?: () => void;
  onCancel?: () => void;
  actions?: ReactNode;
  aside?: ReactNode;
  className?: string;
  compact?: boolean;
}) {
  const { t } = useTranslation();
  const id = useId();
  const top = useRef<HTMLElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const previous = useRef(step);
  useEffect(() => {
    if (step === previous.current) return;
    previous.current = step;
    top.current?.scrollIntoView({ block: 'start', behavior: 'instant' });
    heading.current?.focus({ preventScroll: true });
  }, [step]);

  return (
    <section
      ref={top}
      aria-labelledby={id}
      data-create-flow=""
      className={cn(
        '@container/flow mx-auto min-w-0 w-full max-w-3xl',
        !compact && 'px-1 pt-3 pb-8 sm:px-5 sm:pt-7',
        className,
      )}
    >
      <div className="mb-6 flex items-center justify-between gap-4">
        <div className="flex min-w-0 items-center gap-3 text-sm font-medium @xl/flow:hidden">
          <span
            className="shrink-0 rounded-lg bg-(--lb-selection) px-2 py-1 text-(--lb-link) tabular-nums"
            aria-hidden
          >
            {step + 1} / {steps.length}
          </span>
          <span className="sr-only">
            {t('sidebarGuide.progress', {
              current: step + 1,
              total: steps.length,
            })}
          </span>
          <span className="wrap-anywhere">{steps[step]}</span>
        </div>
        <ol
          className="hidden min-w-0 flex-1 items-center gap-2 text-sm @xl/flow:flex"
          aria-label={t('sidebarGuide.progress', {
            current: step + 1,
            total: steps.length,
          })}
        >
          {steps.map((label, i) => (
            <li
              key={i}
              aria-current={step === i ? 'step' : undefined}
              className={cn(
                'flex min-w-0 items-center gap-2',
                i === step
                  ? 'font-medium text-foreground'
                  : 'text-muted-foreground',
              )}
            >
              {i > 0 && (
                <span
                  aria-hidden
                  className="mr-1 h-px w-4 shrink-0 bg-border @lg/flow:w-7"
                />
              )}
              <span
                aria-hidden
                className={cn(
                  'grid size-6 shrink-0 place-items-center rounded-full text-xs font-medium tabular-nums',
                  i === step
                    ? 'bg-primary text-primary-foreground'
                    : i < step
                      ? 'bg-(--lb-selection) text-(--lb-link)'
                      : 'bg-muted text-muted-foreground',
                )}
              >
                {i < step ? <Check className="size-3.5" /> : i + 1}
              </span>
              <span className="wrap-anywhere">{label}</span>
            </li>
          ))}
        </ol>
        {onCancel && (
          <Button
            variant="ghost"
            type="button"
            size="sm"
            className="text-muted-foreground"
            onClick={onCancel}
          >
            {t('common.cancel')}
          </Button>
        )}
      </div>
      <h1
        id={id}
        ref={heading}
        tabIndex={-1}
        className={cn(
          'font-semibold tracking-tight text-balance wrap-anywhere outline-none',
          compact ? 'text-xl' : 'text-[22px] sm:text-[26px]',
        )}
      >
        {title}
      </h1>
      {description && (
        <div className="mt-2 max-w-prose text-sm leading-relaxed text-pretty text-muted-foreground">
          {description}
        </div>
      )}
      <div className="mt-6 min-w-0">{children}</div>
      {(actions || aside || onBack) && (
        <div className="mt-7 flex flex-wrap items-center gap-x-4 gap-y-2">
          {onBack && (
            <Button
              variant="ghost"
              type="button"
              className="-ml-2 min-h-10"
              onClick={onBack}
            >
              <ArrowLeft />
              {t('common.back')}
            </Button>
          )}
          {aside}
          {actions && (
            <div className="ml-auto flex max-w-full flex-wrap items-center justify-end gap-2 [&>button]:min-h-10 [&>button]:h-auto [&>button]:max-w-full [&>button]:whitespace-normal">
              {actions}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export function CreateChoice({
  icon,
  title,
  description,
  selected,
  onClick,
  disabled,
}: {
  icon?: ReactNode;
  title: string;
  description?: ReactNode;
  selected?: boolean;
  onClick: () => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      aria-pressed={selected}
      onClick={onClick}
      disabled={disabled}
      className={cn(
        'group flex w-full min-w-0 cursor-pointer items-center gap-4 rounded-2xl border p-4 text-left transition-colors focus-visible:outline-2 focus-visible:outline-ring disabled:cursor-not-allowed disabled:opacity-50 sm:p-5',
        selected
          ? 'border-(--lb-active-border) bg-(--lb-selection)'
          : 'bg-card enabled:hover:border-(--lb-active-border) enabled:hover:bg-accent/50',
      )}
    >
      {icon && (
        <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-muted text-(--lb-link) [&>svg]:size-5">
          {icon}
        </span>
      )}
      <span className="flex min-w-0 flex-1 flex-col gap-1">
        <span className="font-medium wrap-anywhere">{title}</span>
        {description && (
          <span className="text-sm leading-relaxed text-pretty text-muted-foreground">
            {description}
          </span>
        )}
      </span>
      {selected ? (
        <Check className="size-4 shrink-0 text-(--lb-link)" />
      ) : (
        <ChevronRight className="size-4 shrink-0 text-muted-foreground group-hover:text-(--lb-link)" />
      )}
    </button>
  );
}
