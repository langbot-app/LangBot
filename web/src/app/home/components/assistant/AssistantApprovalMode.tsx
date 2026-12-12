import { useTranslation } from 'react-i18next';
import {
  Check,
  ChevronDown,
  ListChecks,
  Loader2,
  ShieldCheck,
  Zap,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { cn } from '@/lib/utils';
import type { ApprovalMode } from './types';

export const APPROVAL_MODES: ApprovalMode[] = [
  'auto',
  'pre_approval',
  'checkpoint',
];

export const DEFAULT_APPROVAL_MODE: ApprovalMode = 'pre_approval';

export function isApprovalMode(value: unknown): value is ApprovalMode {
  return APPROVAL_MODES.includes(value as ApprovalMode);
}

const ICONS = {
  auto: Zap,
  pre_approval: ShieldCheck,
  checkpoint: ListChecks,
} as const;

// Amber warns that Auto runs changes unattended; the gated modes stay calm.
const TONES = {
  auto: 'text-amber-600 dark:text-amber-400',
  pre_approval: 'text-emerald-600 dark:text-emerald-400',
  checkpoint: 'text-sky-600 dark:text-sky-400',
} as const;

const TILES = {
  auto: 'bg-amber-500/10',
  pre_approval: 'bg-emerald-500/10',
  checkpoint: 'bg-sky-500/10',
} as const;

// The trigger keeps its tint on hover instead of the ghost button's grey.
const TRIGGERS = {
  auto: 'bg-amber-500/10 text-amber-700 hover:bg-amber-500/20 hover:text-amber-700 dark:text-amber-300 dark:hover:text-amber-300',
  pre_approval:
    'bg-emerald-500/10 text-emerald-700 hover:bg-emerald-500/20 hover:text-emerald-700 dark:text-emerald-300 dark:hover:text-emerald-300',
  checkpoint:
    'bg-sky-500/10 text-sky-700 hover:bg-sky-500/20 hover:text-sky-700 dark:text-sky-300 dark:hover:text-sky-300',
} as const;

/** How much of a conversation's work waits for the member; the server enforces it. */
export default function AssistantApprovalMode({
  value,
  disabled,
  saving,
  onChange,
  iconOnly,
}: {
  value: ApprovalMode;
  disabled?: boolean;
  saving?: boolean;
  onChange: (mode: ApprovalMode) => void;
  /** Render as a square icon button to match other toolbar buttons. */
  iconOnly?: boolean;
}) {
  const { t } = useTranslation();
  const Icon = ICONS[value];
  const name = t(`assistant.approvalMode.${value}`);
  const current = t('assistant.approvalMode.current', { mode: name });
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild disabled={disabled}>
        <Button
          type="button"
          variant="ghost"
          size={iconOnly ? 'icon' : 'sm'}
          className={cn(
            iconOnly
              ? 'size-7 rounded-lg'
              : 'h-7 shrink-0 gap-1 rounded-lg px-2 text-xs font-medium',
            TRIGGERS[value],
          )}
          aria-label={current}
          aria-busy={saving || undefined}
          title={current}
          data-testid="assistant-approval-mode"
          data-mode={value}
        >
          {saving ? (
            <Loader2 className="size-3.5 animate-spin opacity-60" />
          ) : (
            <Icon className="size-3.5" />
          )}
          {!iconOnly && (
            <>
              <span className="hidden max-w-28 truncate @[26rem]:inline">
                {name}
              </span>
              <ChevronDown className="size-3 opacity-60" />
            </>
          )}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        side="top"
        className="w-[min(20rem,calc(100vw-2rem))] p-1.5"
      >
        <DropdownMenuLabel className="px-2 pb-1 text-xs font-normal text-muted-foreground">
          {t('assistant.approvalMode.label')}
        </DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={value}
          onValueChange={(mode) => {
            if (isApprovalMode(mode) && mode !== value) onChange(mode);
          }}
          className="space-y-0.5"
        >
          {APPROVAL_MODES.map((mode) => {
            const ModeIcon = ICONS[mode];
            const selected = mode === value;
            return (
              <DropdownMenuRadioItem
                key={mode}
                value={mode}
                // The trailing check replaces the stock leading dot.
                className={cn(
                  'items-start gap-2.5 rounded-md py-2 pr-8 pl-2 [&>span:first-child]:hidden',
                  selected && 'bg-accent/60',
                )}
              >
                <span
                  className={cn(
                    'mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-md',
                    TILES[mode],
                  )}
                >
                  <ModeIcon className={cn('size-4', TONES[mode])} />
                </span>
                <div className="min-w-0 space-y-0.5">
                  <p className="flex items-center gap-1.5 text-sm font-medium">
                    {t(`assistant.approvalMode.${mode}`)}
                    {mode === DEFAULT_APPROVAL_MODE && (
                      <Badge
                        variant="secondary"
                        className="h-4 px-1.5 text-[10px] font-normal"
                      >
                        {t('assistant.approvalMode.default')}
                      </Badge>
                    )}
                  </p>
                  <p className="text-xs leading-snug text-muted-foreground">
                    {t(`assistant.approvalMode.${mode}Description`)}
                  </p>
                </div>
                {selected && (
                  <Check className="absolute top-2.5 right-2.5 size-4 text-primary" />
                )}
              </DropdownMenuRadioItem>
            );
          })}
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <p className="px-2 pt-1 pb-1.5 text-xs leading-snug text-muted-foreground">
          {t('assistant.approvalMode.scopeHint')}
        </p>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
