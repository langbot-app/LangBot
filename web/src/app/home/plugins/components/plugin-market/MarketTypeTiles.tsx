import { useRef } from 'react';
import styles from '../../plugins.module.css';
import type { LucideIcon } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { cn } from '@/lib/utils';

export interface TypeTileOption {
  value: string;
  label: string;
  description: string;
  icon: LucideIcon;
}

export interface ChipOption {
  value: string;
  label: string;
  icon?: LucideIcon | null;
}

/** Mirror the segmented selector in Space's catalog without a second row of descriptions. */
export function MarketTypeTiles({
  options,
  value,
  onChange,
  className,
}: {
  options: TypeTileOption[];
  className?: string;
  value: string;
  onChange: (value: string) => void;
}) {
  // Mouse users switch on press (feels instant); keyboard and touch still
  // switch on click so Enter/Space work and touch scrolling is not hijacked.
  const pressedByMouse = useRef(false);
  return (
    <div
      className={cn(
        styles.catalogChoices,
        'flex min-w-0 gap-1 overflow-x-auto p-1',
        className,
      )}
    >
      {options.map((o) => {
        const Icon = o.icon;
        const active = value === o.value;
        return (
          <Button
            key={o.value}
            type="button"
            variant="ghost"
            aria-pressed={active}
            onPointerDown={(e) => {
              pressedByMouse.current = e.pointerType === 'mouse';
              if (pressedByMouse.current && e.button === 0 && !active) {
                onChange(o.value);
              }
            }}
            onClick={(e) => {
              if (e.detail === 0 || !pressedByMouse.current) onChange(o.value);
            }}
            title={o.description}
            className="flex-auto shrink-0 select-none justify-center gap-1.5 px-2 @lg/market:px-3"
          >
            <Icon className="hidden @lg/market:block" strokeWidth={1.75} />
            <span className="text-sm font-medium">{o.label}</span>
          </Button>
        );
      })}
    </div>
  );
}

/** Single-select chips for secondary filters (plugin components, Runner usage). */
export function MarketChipRow({
  options,
  value,
  onChange,
  size = 'default',
}: {
  options: ChipOption[];
  value: string;
  onChange: (value: string) => void;
  size?: 'default' | 'sm';
}) {
  return (
    <ToggleGroup
      type="single"
      variant="default"
      size="sm"
      spacing={2}
      value={value}
      onValueChange={(v) => v && onChange(v)}
      className={cn(styles.catalogChoices, 'w-max shrink-0 justify-start')}
    >
      {options.map((o) => {
        const Icon = o.icon;
        return (
          <ToggleGroupItem
            key={o.value}
            value={o.value}
            aria-label={o.label}
            className={cn(
              'shrink-0 cursor-pointer px-3',
              size === 'sm' ? 'text-xs' : 'text-sm',
            )}
          >
            {Icon && <Icon className="size-3.5" />}
            {o.label}
          </ToggleGroupItem>
        );
      })}
    </ToggleGroup>
  );
}
