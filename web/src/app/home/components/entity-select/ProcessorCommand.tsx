import { Check } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { ProcessorOption, type ProcessorKind } from './EntityOptions';

export interface ProcessorGroup {
  heading: string;
  items: {
    value: string;
    kind: ProcessorKind;
    name: string;
    emoji?: string | null;
  }[];
}

/** Searchable list of processors, with their icons. */
export default function ProcessorCommand({
  groups,
  value,
  onSelect,
}: {
  groups: ProcessorGroup[];
  value: string;
  onSelect: (value: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <Command>
      <CommandInput placeholder={t('bots.searchTarget')} className="h-8" />
      <CommandList>
        <CommandEmpty>{t('bots.noTargetFound')}</CommandEmpty>
        {groups
          .filter((group) => group.items.length > 0)
          .map((group) => (
            <CommandGroup key={group.heading} heading={group.heading}>
              {group.items.map((item) => (
                <CommandItem
                  key={item.value}
                  value={`${item.value}:${item.name}`}
                  onSelect={() => onSelect(item.value)}
                >
                  <ProcessorOption {...item} />
                  {item.value === value && (
                    <Check className="ml-auto size-3.5 shrink-0" />
                  )}
                </CommandItem>
              ))}
            </CommandGroup>
          ))}
      </CommandList>
    </Command>
  );
}
