import {
  MODEL_SELECT_TRIGGER_CLASS,
  MODEL_SELECT_ITEM_CLASS,
  MODEL_SELECT_MENU_CLASS,
} from '@/app/home/components/entity-select/model-select-styles';
import { useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Bot, ChevronsUpDown } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ClearableInput } from '@/components/ui/clearable-input';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { cn } from '@/lib/utils';
import type { KnowledgeBase, LLMModel } from '@/app/infra/entities/api';
import { systemInfo } from '@/app/infra/http';
import {
  BotOption,
  KnowledgeBaseOption,
  ModelOption,
  ProcessorOption,
} from '@/app/home/components/entity-select/EntityOptions';
import ProcessorCommand, {
  type ProcessorGroup,
} from '@/app/home/components/entity-select/ProcessorCommand';
import { sortModelsByCatalog } from '@/app/home/components/model-availability/sort-models';
import { useLangBotModelAvailability } from '@/app/home/components/model-availability/useLangBotModelAvailability';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '@/app/home/components/models-dialog/types';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { useEditor } from './EditorContext';

export function Field({
  label,
  hint,
  error,
  children,
  action,
}: {
  label: string;
  hint?: string;
  error?: string;
  children: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <Label className="text-sm font-medium">{label}</Label>
        {action}
      </div>
      {children}
      {error ? (
        <p className="text-xs text-destructive">{error}</p>
      ) : (
        hint && <p className="text-xs text-muted-foreground">{hint}</p>
      )}
    </div>
  );
}

/** First error message reported for a step field (or any nested path of it). */
export function useFieldError(stepId: string) {
  const { t } = useTranslation();
  const { issues } = useEditor();
  return (field: string) => {
    const issue = issues.find(
      (item) =>
        item.node_id === stepId &&
        item.severity === 'error' &&
        (item.field === field ||
          item.field === `config.${field}` ||
          item.field?.startsWith(`config.${field}.`)),
    );
    return issue
      ? t(`workflows.issues.${issue.code}`, { defaultValue: issue.code })
      : undefined;
  };
}

/** The select reports '' when its options change under it; nobody picked that. */
const picked = (onChange: (value: string) => void) => (value: string) => {
  if (value) onChange(value);
};

export function ModelSelect({
  value,
  onChange,
  invalid,
  kind = 'llm',
}: {
  value: string;
  onChange: (value: string) => void;
  invalid?: boolean;
  kind?: 'llm' | 'tts' | 'asr';
}) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const { metadata, loaded } = useLangBotModelAvailability(
    !systemInfo.disable_models_service,
  );
  const models = {
    llm: resources.models,
    tts: resources.ttsModels,
    asr: resources.asrModels,
  }[kind];
  if (!models.length) {
    return (
      <p className="rounded-(--lb-radius-button) bg-muted/70 px-3 py-2 text-sm text-muted-foreground">
        {t(`workflows.form.noModels${kind === 'llm' ? '' : 'Speech'}`)}
      </p>
    );
  }
  const providers = new Map<string, LLMModel[]>();
  for (const model of models) {
    const name = model.provider?.name || model.provider?.requester || '—';
    providers.set(name, [...(providers.get(name) ?? []), model]);
  }
  return (
    <Select value={value || undefined} onValueChange={picked(onChange)}>
      <SelectTrigger
        className={cn(
          MODEL_SELECT_TRIGGER_CLASS,
          invalid && 'border-destructive',
        )}
        aria-label={t('workflows.form.model')}
      >
        <SelectValue placeholder={t('workflows.form.pickModel')} />
      </SelectTrigger>
      <SelectContent className={MODEL_SELECT_MENU_CLASS}>
        {[...providers].map(([name, group]) => {
          const requester = group[0].provider?.requester;
          return (
            <SelectGroup key={name}>
              <SelectLabel>{name}</SelectLabel>
              {(requester === LANGBOT_MODELS_PROVIDER_REQUESTER
                ? sortModelsByCatalog(group, metadata)
                : group
              ).map((model) => (
                <SelectItem
                  key={model.uuid}
                  value={model.uuid}
                  className={MODEL_SELECT_ITEM_CLASS}
                >
                  <ModelOption
                    model={model}
                    metadata={metadata}
                    loaded={loaded}
                    icon
                  />
                </SelectItem>
              ))}
            </SelectGroup>
          );
        })}
      </SelectContent>
    </Select>
  );
}

const CURRENT_BOT = '_current';

/** Bots with their platform icons; `current` offers the bot that is running. */
export function BotSelect({
  value,
  onChange,
  current = false,
}: {
  value: string;
  onChange: (value: string | undefined) => void;
  current?: boolean;
}) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  return (
    <Select
      value={value || (current ? CURRENT_BOT : undefined)}
      onValueChange={(next) =>
        next && onChange(next === CURRENT_BOT ? undefined : next)
      }
    >
      <SelectTrigger
        className="w-full"
        aria-label={t('workflows.triggers.bot')}
      >
        <SelectValue placeholder={t('bots.selectBot')} />
      </SelectTrigger>
      <SelectContent>
        {current && (
          <SelectItem value={CURRENT_BOT}>
            <span className="flex min-w-0 items-center gap-2">
              <Bot className="size-4 shrink-0 text-muted-foreground" />
              <span className="truncate">{t('workflows.send.currentBot')}</span>
            </span>
          </SelectItem>
        )}
        {resources.bots.map((bot) => (
          <SelectItem key={bot.uuid} value={bot.uuid}>
            <BotOption bot={bot} />
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

export function KnowledgeBaseSelect({
  value,
  onChange,
  invalid,
}: {
  value: string;
  onChange: (value: string) => void;
  invalid?: boolean;
}) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const engines = new Map<string, KnowledgeBase[]>();
  for (const base of resources.knowledgeBases) {
    const name = base.knowledge_engine?.name
      ? extractI18nObject(base.knowledge_engine.name)
      : t('knowledge.unknownEngine');
    if (base.uuid) engines.set(name, [...(engines.get(name) ?? []), base]);
  }
  return (
    <Select value={value || undefined} onValueChange={picked(onChange)}>
      <SelectTrigger
        className={cn('w-full', invalid && 'border-destructive')}
        aria-label={t('workflows.knowledge.base')}
      >
        <SelectValue placeholder={t('knowledge.selectKnowledgeBase')} />
      </SelectTrigger>
      <SelectContent>
        {[...engines].map(([name, bases]) => (
          <SelectGroup key={name}>
            <SelectLabel>{name}</SelectLabel>
            {bases.map((base) => (
              <SelectItem key={base.uuid} value={base.uuid!}>
                <KnowledgeBaseOption base={base} />
              </SelectItem>
            ))}
          </SelectGroup>
        ))}
      </SelectContent>
    </Select>
  );
}

/** Processors and workflows, searchable, with their icons. */
export function ProcessorSelect({
  value,
  groups,
  onChange,
  placeholder,
  invalid,
}: {
  value: string;
  groups: ProcessorGroup[];
  onChange: (value: string) => void;
  placeholder: string;
  invalid?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const current = groups
    .flatMap((group) => group.items)
    .find((item) => item.value === value);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open}
          aria-label={placeholder}
          className={cn(
            'w-full min-w-0 justify-between px-3 font-normal',
            invalid && 'border-destructive',
          )}
        >
          {current ? (
            <ProcessorOption {...current} />
          ) : (
            <span className="truncate text-muted-foreground">
              {placeholder}
            </span>
          )}
          <ChevronsUpDown className="size-3.5 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        className="w-(--radix-popover-trigger-width) min-w-60 p-0"
        align="start"
      >
        <ProcessorCommand
          groups={groups}
          value={value}
          onSelect={(next) => {
            setOpen(false);
            onChange(next);
          }}
        />
      </PopoverContent>
    </Popover>
  );
}

export function OptionSelect({
  value,
  options,
  onChange,
  ariaLabel,
  className,
  placeholder,
}: {
  value: string;
  options: { value: string; label: string; icon?: ReactNode }[];
  onChange: (value: string) => void;
  ariaLabel?: string;
  className?: string;
  placeholder?: string;
}) {
  return (
    <Select value={value} onValueChange={picked(onChange)}>
      <SelectTrigger className={cn('w-full', className)} aria-label={ariaLabel}>
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent>
        {options.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.icon ? (
              <span className="flex min-w-0 items-center gap-2">
                {option.icon}
                <span className="truncate">{option.label}</span>
              </span>
            ) : (
              option.label
            )}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

export function GroupedSelect({
  value,
  groups,
  onChange,
  placeholder,
  invalid,
}: {
  value: string;
  groups: { label: string; options: { value: string; label: string }[] }[];
  onChange: (value: string) => void;
  placeholder: string;
  invalid?: boolean;
}) {
  return (
    <Select value={value || undefined} onValueChange={picked(onChange)}>
      <SelectTrigger className={cn('w-full', invalid && 'border-destructive')}>
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent>
        {groups
          .filter((group) => group.options.length)
          .map((group) => (
            <SelectGroup key={group.label}>
              <SelectLabel>{group.label}</SelectLabel>
              {group.options.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectGroup>
          ))}
      </SelectContent>
    </Select>
  );
}

/** Free-text list (commas or spaces); parsed when the field loses focus. */
export function ListInput({
  value,
  onChange,
  clean = (item) => item,
  placeholder,
  className,
}: {
  value: string[];
  onChange: (value: string[]) => void;
  clean?: (item: string) => string;
  placeholder?: string;
  className?: string;
}) {
  const [text, setText] = useState(value.join(' '));
  const commit = () => {
    const items = text
      .split(/[\s,，]+/)
      .map(clean)
      .filter(Boolean);
    setText(items.join(' '));
    onChange(items);
  };
  return (
    <ClearableInput
      className={className}
      value={text}
      placeholder={placeholder}
      onChange={(event) => setText(event.target.value)}
      onBlur={commit}
    />
  );
}
