import { useTranslation } from 'react-i18next';
import { ChevronDown, ListChecks, ShieldCheck, Zap } from 'lucide-react';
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

/** How much of a conversation's work waits for the member; the server enforces it. */
export default function AssistantApprovalMode({
  value,
  disabled,
  onChange,
}: {
  value: ApprovalMode;
  disabled?: boolean;
  onChange: (mode: ApprovalMode) => void;
}) {
  const { t } = useTranslation();
  const Icon = ICONS[value];
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild disabled={disabled}>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 shrink-0 gap-1 rounded-lg px-2 text-xs"
          aria-label={t('assistant.approvalMode.label')}
          title={t('assistant.approvalMode.label')}
          data-testid="assistant-approval-mode"
        >
          <Icon className="size-3.5" />
          {/* The icon alone names the mode where the composer is narrow. */}
          <span className="hidden @[30rem]:inline">
            {t(`assistant.approvalMode.${value}`)}
          </span>
          <ChevronDown className="size-3 opacity-60" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" side="top" className="w-72">
        <DropdownMenuLabel className="text-xs text-muted-foreground">
          {t('assistant.approvalMode.label')}
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuRadioGroup
          value={value}
          onValueChange={(mode) => {
            if (isApprovalMode(mode) && mode !== value) onChange(mode);
          }}
        >
          {APPROVAL_MODES.map((mode) => {
            const ModeIcon = ICONS[mode];
            return (
              <DropdownMenuRadioItem
                key={mode}
                value={mode}
                className="items-start py-2"
              >
                <ModeIcon className="mt-0.5 size-4 shrink-0" />
                <div className="min-w-0 space-y-0.5">
                  <p className="text-sm font-medium">
                    {t(`assistant.approvalMode.${mode}`)}
                  </p>
                  <p className="text-xs leading-snug text-muted-foreground">
                    {t(`assistant.approvalMode.${mode}Description`)}
                  </p>
                </div>
              </DropdownMenuRadioItem>
            );
          })}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
