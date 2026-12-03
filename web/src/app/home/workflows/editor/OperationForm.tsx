import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronsUpDown } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import type { WorkflowOperation } from '@/app/infra/entities/api';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { useEditor } from './EditorContext';
import { Field, useFieldError } from './fields';
import { str, type FormProps } from './forms';
import ParamFields, { type ParamSchema } from './ParamFields';

function Risk({ risk }: { risk: WorkflowOperation['risk'] }) {
  const { t } = useTranslation();
  if (risk === 'read') return null;
  return (
    <Badge
      variant={risk === 'dangerous' ? 'destructive' : 'secondary'}
      className="shrink-0 font-normal"
    >
      {t(`workflows.operation.risk.${risk}`)}
    </Badge>
  );
}

function OperationSelect({
  operations,
  value,
  missing,
  invalid,
  onChange,
}: {
  operations: WorkflowOperation[];
  value?: WorkflowOperation;
  missing?: string;
  invalid?: boolean;
  onChange: (operation: WorkflowOperation) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const groups = new Map<string, WorkflowOperation[]>();
  for (const item of operations) {
    const name = extractI18nObject(item.group);
    groups.set(name, [...(groups.get(name) ?? []), item]);
  }
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open}
          aria-invalid={invalid}
          aria-label={t('workflows.operation.operation')}
          className="w-full min-w-0 justify-between px-3 font-normal"
        >
          <span
            className={value ? 'truncate' : 'truncate text-muted-foreground'}
          >
            {value
              ? extractI18nObject(value.label)
              : missing || t('workflows.operation.choose')}
          </span>
          <ChevronsUpDown className="size-3.5 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        className="w-(--radix-popover-trigger-width) min-w-72 p-0"
        align="start"
      >
        <Command>
          <CommandInput
            placeholder={t('workflows.operation.search')}
            className="h-8"
          />
          <CommandList>
            <CommandEmpty>{t('workflows.operation.none')}</CommandEmpty>
            {[...groups].map(([name, items]) => (
              <CommandGroup key={name} heading={name}>
                {items.map((item) => (
                  <CommandItem
                    key={item.id}
                    value={`${item.id} ${Object.values(item.label).join(' ')} ${name}`}
                    disabled={!item.grantable}
                    onSelect={() => {
                      setOpen(false);
                      onChange(item);
                    }}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">
                        {extractI18nObject(item.label)}
                      </span>
                      {!item.grantable && (
                        <span className="block truncate text-xs text-muted-foreground">
                          {t('workflows.operation.denied')}
                        </span>
                      )}
                    </span>
                    <Risk risk={item.risk} />
                    {value?.id === item.id && (
                      <Check className="size-3.5 shrink-0" />
                    )}
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

/** One operation of LangBot itself: bots, chats, knowledge, storage… */
export default function OperationForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const error = useFieldError(step.id);
  const params = (config.params ?? {}) as Record<string, unknown>;
  const operation = resources.operations.find(
    (item) => item.id === config.operation,
  );
  const schema = (operation?.input_schema ?? {}) as ParamSchema;
  return (
    <>
      <Field
        label={t('workflows.operation.operation')}
        hint={t('workflows.operation.hint')}
        error={error('operation')}
      >
        <OperationSelect
          operations={resources.operations}
          value={operation}
          missing={operation ? undefined : str(config.operation)}
          invalid={Boolean(error('operation'))}
          onChange={(next) =>
            set({
              operation: next.id,
              params: Object.fromEntries(
                Object.entries(
                  (next.input_schema as ParamSchema).properties ?? {},
                ).map(([key, param]) => [
                  key,
                  str(params[key]) || (param.enum ? str(param.default) : ''),
                ]),
              ),
            })
          }
        />
      </Field>
      {operation && operation.risk !== 'read' && (
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <Risk risk={operation.risk} />
          {t('workflows.operation.riskHint')}
        </div>
      )}
      <ParamFields
        stepId={step.id}
        schema={schema}
        params={params}
        onChange={(next) => set({ params: next })}
      />
    </>
  );
}
