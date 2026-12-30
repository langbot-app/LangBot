import { useState } from 'react';
import { AlertTriangle, ChevronRight, type LucideIcon } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Collapsible, CollapsibleTrigger } from '@/components/ui/collapsible';
import { cn } from '@/lib/utils';

/** One setting: icon, name and a plain-language summary; expands to edit. */
export function SettingRow({
  id,
  icon: Icon,
  title,
  summary,
  warning,
  defaultOpen = false,
  guide,
  children,
}: {
  id: string;
  icon: LucideIcon;
  title: string;
  summary: string;
  warning?: boolean;
  defaultOpen?: boolean;
  guide?: string;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      data-policy-setting={id}
      data-guide={guide}
    >
      <CollapsibleTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          className="grid h-auto w-full grid-cols-[auto_minmax(0,1fr)_auto] gap-x-3 gap-y-1 px-3 py-3 @lg/settings:grid-cols-[auto_10rem_minmax(0,1fr)_auto] text-left font-normal hover:bg-muted data-[state=open]:bg-muted"
        >
          <Icon className="size-4 shrink-0 text-muted-foreground" />
          <span className="text-sm font-medium whitespace-normal wrap-anywhere">
            {title}
          </span>
          <span
            className={cn(
              'col-start-2 row-start-2 min-w-0 text-sm whitespace-normal text-muted-foreground wrap-anywhere @lg/settings:col-start-auto @lg/settings:row-start-auto',
              warning && 'text-amber-700 dark:text-amber-400',
            )}
            data-policy-summary
          >
            {warning && (
              <AlertTriangle className="mr-1 inline size-3.5 -translate-y-px" />
            )}
            {summary}
          </span>
          <ChevronRight
            className={cn(
              'col-start-3 row-start-1 size-4 shrink-0 text-muted-foreground transition-transform @lg/settings:col-start-auto @lg/settings:row-start-auto',
              open && 'rotate-90',
            )}
          />
        </Button>
      </CollapsibleTrigger>
      {/* Stay mounted while folded: an invalid draft inside still blocks
          saving, and edits are never dropped by collapsing the row. */}
      <div hidden={!open} className="space-y-4 px-3 pt-4 pb-5 sm:pl-10">
        {children}
      </div>
    </Collapsible>
  );
}

export function SettingGroup({
  title,
  hint,
  children,
}: {
  title: string;
  hint?: string;
  children: React.ReactNode;
}) {
  return (
    <section className="space-y-2" aria-label={title}>
      <div>
        <h3 className="text-sm font-semibold">{title}</h3>
        {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
      </div>
      <div className="@container/settings min-w-0 space-y-1 rounded-(--lb-radius-card) border bg-card p-1">
        {children}
      </div>
    </section>
  );
}
