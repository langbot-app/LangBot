import { BrainCircuit, ChevronDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { ReasoningLevel } from '@/app/infra/entities/api';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Slider } from '@/components/ui/slider';

export const REASONING_LEVELS: ReasoningLevel[] = [
  'provider_default',
  'disabled',
  'enabled',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
];

export const REASONING_LEVEL_LABEL_KEYS: Record<ReasoningLevel, string> = {
  provider_default: 'models.reasoningLevels.providerDefault',
  disabled: 'models.reasoningLevels.disabled',
  enabled: 'models.reasoningLevels.enabled',
  minimal: 'models.reasoningLevels.minimal',
  low: 'models.reasoningLevels.low',
  medium: 'models.reasoningLevels.medium',
  high: 'models.reasoningLevels.high',
  xhigh: 'models.reasoningLevels.xhigh',
  max: 'models.reasoningLevels.max',
};

interface ReasoningLevelPickerProps {
  value: ReasoningLevel;
  levels: ReasoningLevel[];
  disabled?: boolean;
  onChange: (value: ReasoningLevel) => void;
}

export default function ReasoningLevelPicker({
  value,
  levels,
  disabled = false,
  onChange,
}: ReasoningLevelPickerProps) {
  const { t } = useTranslation();
  const safeLevels: ReasoningLevel[] =
    levels.length > 0 ? levels : ['provider_default'];
  const safeValue: ReasoningLevel = safeLevels.includes(value)
    ? value
    : safeLevels[0];
  const currentLabel = t(REASONING_LEVEL_LABEL_KEYS[safeValue]);
  const isExplicit = safeValue !== 'provider_default';
  const currentIndex = Math.max(0, safeLevels.indexOf(safeValue));

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={disabled || safeLevels.length <= 1}
          title={currentLabel}
          aria-label={`${t('models.reasoningLevel')}: ${currentLabel}`}
          className="h-9 min-w-0 max-w-full gap-1.5 px-2.5 text-xs font-normal"
        >
          <BrainCircuit
            className={`size-4 shrink-0 ${isExplicit ? 'text-primary' : 'text-muted-foreground'}`}
          />
          <span className="min-w-0 truncate">{currentLabel}</span>
          <ChevronDown className="size-3.5 shrink-0 text-muted-foreground" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        collisionPadding={16}
        className="w-[272px] max-w-[calc(100vw-2rem)] space-y-3 p-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-1 text-sm">
          <span className="font-medium">{t('models.reasoningLevel')}</span>
          {isExplicit && (
            <span className="text-muted-foreground">{currentLabel}</span>
          )}
        </div>
        {safeLevels.includes('provider_default') && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-auto min-h-8 w-full whitespace-normal py-1 aria-pressed:border-ring aria-pressed:bg-(--lb-selection) aria-pressed:text-(--lb-link)"
            aria-pressed={safeValue === 'provider_default'}
            onClick={() => onChange('provider_default')}
          >
            {t(REASONING_LEVEL_LABEL_KEYS.provider_default)}
          </Button>
        )}
        <Slider
          className="h-7"
          min={0}
          max={Math.max(0, safeLevels.length - 1)}
          step={1}
          value={[currentIndex]}
          aria-label={t('models.reasoningLevel')}
          aria-valuetext={currentLabel}
          onValueChange={([index]) => onChange(safeLevels[index])}
        />
      </PopoverContent>
    </Popover>
  );
}
