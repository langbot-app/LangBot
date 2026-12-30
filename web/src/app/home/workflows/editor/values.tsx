import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AudioLines,
  Braces,
  Hash,
  List,
  Sparkle,
  ToggleLeft,
  Type,
  type LucideIcon,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';
import { runtimeType, type ValueType } from '../lib/types';
import { formatSample } from './variables';

const ICONS: Record<ValueType, LucideIcon> = {
  text: Type,
  number: Hash,
  boolean: ToggleLeft,
  list: List,
  object: Braces,
  voice: AudioLines,
  any: Sparkle,
};

/** Small mark telling text, numbers, yes/no, lists… apart. */
export function TypeIcon({
  type,
  className,
}: {
  type: ValueType;
  className?: string;
}) {
  const { t } = useTranslation();
  const Icon = ICONS[type];
  const label = t(`workflows.types.${type}`);
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          className={cn(
            'inline-flex shrink-0 text-muted-foreground',
            className,
          )}
          data-type={type}
          role="img"
          aria-label={label}
        >
          <Icon className="size-3" />
        </span>
      </TooltipTrigger>
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  );
}

/** The mark with its name. */
export function TypeLabel({ type }: { type: ValueType }) {
  const { t } = useTranslation();
  const Icon = ICONS[type];
  return (
    <span className="inline-flex shrink-0 items-center gap-1 text-xs text-muted-foreground">
      <Icon className="size-3" />
      {t(`workflows.types.${type}`)}
    </span>
  );
}

function Value({ value }: { value: unknown }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const nested = value !== null && typeof value === 'object';
  const short = formatSample(value, t);
  if (!nested)
    return short ? (
      <span className="min-w-0 whitespace-pre-wrap break-words">
        {typeof value === 'string' ? value : short}
      </span>
    ) : (
      <span className="text-muted-foreground/70">
        {t('workflows.types.empty')}
      </span>
    );
  if (!Object.keys(value as object).length)
    return (
      <span className="text-muted-foreground/70">
        {t('workflows.types.empty')}
      </span>
    );
  return (
    <span className="block min-w-0">
      <Button
        type="button"
        variant="link"
        className="h-auto max-w-full justify-start truncate p-0 text-xs font-normal"
        onClick={() => setOpen(!open)}
      >
        {short}
      </Button>
      {open && (
        <pre className="mt-1 max-h-48 overflow-auto rounded-md bg-muted/60 p-2 text-xs whitespace-pre-wrap break-all">
          {JSON.stringify(value, null, 2)}
        </pre>
      )}
    </span>
  );
}

/** Values of a run: name, kind and content, without any code. */
export function ValueList({
  title,
  values,
  label,
  show = (_, value) => value,
  className,
}: {
  title: string;
  values: unknown;
  label: (key: string) => string;
  show?: (key: string, value: unknown) => unknown;
  className?: string;
}) {
  const entries =
    values && typeof values === 'object'
      ? Object.entries(values as Record<string, unknown>)
      : [];
  return (
    <div className={cn('min-w-0 space-y-1.5', className)}>
      <p className="text-xs text-muted-foreground">{title}</p>
      <dl className="max-h-64 space-y-1 overflow-auto rounded-(--lb-radius-button) bg-muted/70 text-xs">
        {entries.map(([key, value]) => (
          <div
            key={key}
            className="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-2 px-2.5 py-1.5"
          >
            <dt className="flex min-w-0 items-start gap-1.5 text-muted-foreground">
              <TypeIcon type={runtimeType(value)} className="mt-0.5" />
              <span className="min-w-0 break-words">{label(key)}</span>
            </dt>
            <dd className="min-w-0">
              <Value value={show(key, value)} />
            </dd>
          </div>
        ))}
        {!entries.length && <p className="px-2.5 py-1.5">—</p>}
      </dl>
    </div>
  );
}
