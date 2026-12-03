import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Check,
  ChevronsUpDown,
  Plug,
  Puzzle,
  Sparkles,
  Wrench,
} from 'lucide-react';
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
import { AuthenticatedPluginIcon } from '@/components/AuthenticatedPluginIcon';
import type { PluginTool } from '@/app/infra/entities/api';

export function ToolIcon({ tool }: { tool: PluginTool }) {
  if (tool.source === 'plugin' && tool.source_id?.includes('/')) {
    const [author, name] = tool.source_id.split('/');
    return (
      <AuthenticatedPluginIcon
        author={author}
        name={name}
        className="size-4 shrink-0 rounded-sm object-cover"
      />
    );
  }
  const Icon =
    tool.source === 'mcp'
      ? Plug
      : tool.source === 'skill'
        ? Sparkles
        : tool.source === 'plugin'
          ? Puzzle
          : Wrench;
  return <Icon className="size-4 shrink-0 text-muted-foreground" />;
}

const keyOf = (tool: PluginTool) =>
  `${tool.source ?? ''}:${tool.source_id ?? ''}:${tool.name}`;

/** Tools of plugins and MCP servers, grouped by where they come from. */
export default function ToolSelect({
  tools,
  value,
  missing,
  onChange,
}: {
  tools: PluginTool[];
  value?: PluginTool;
  /** Name of a chosen tool that is no longer there. */
  missing?: string;
  onChange: (tool: PluginTool) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const groups = new Map<string, PluginTool[]>();
  for (const tool of tools) {
    const name = tool.source_name || t('agents.langbotBuiltIn');
    groups.set(name, [...(groups.get(name) ?? []), tool]);
  }
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open}
          aria-label={t('workflows.tool.tool')}
          className="w-full min-w-0 justify-between px-3 font-normal"
        >
          {value ? (
            <span className="flex min-w-0 items-center gap-2">
              <ToolIcon tool={value} />
              <span className="truncate">{value.name}</span>
            </span>
          ) : (
            <span className="truncate text-muted-foreground">
              {missing
                ? t('workflows.tool.missing', { name: missing })
                : t('workflows.tool.choose')}
            </span>
          )}
          <ChevronsUpDown className="size-3.5 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        className="w-(--radix-popover-trigger-width) min-w-72 p-0"
        align="start"
      >
        <Command>
          <CommandInput
            placeholder={t('workflows.tool.search')}
            className="h-8"
          />
          <CommandList>
            <CommandEmpty>{t('workflows.tool.none')}</CommandEmpty>
            {[...groups].map(([name, items]) => (
              <CommandGroup key={name} heading={name}>
                {items.map((tool) => (
                  <CommandItem
                    key={keyOf(tool)}
                    value={`${keyOf(tool)} ${tool.human_desc || tool.description}`}
                    onSelect={() => {
                      setOpen(false);
                      onChange(tool);
                    }}
                  >
                    <ToolIcon tool={tool} />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">{tool.name}</span>
                      <span className="block truncate text-xs text-muted-foreground">
                        {tool.human_desc || tool.description}
                      </span>
                    </span>
                    {value && keyOf(value) === keyOf(tool) && (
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
