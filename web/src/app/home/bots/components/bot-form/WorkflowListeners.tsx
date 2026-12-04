import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Plus, Settings2, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Switch } from '@/components/ui/switch';
import ProcessorCommand from '@/app/home/components/entity-select/ProcessorCommand';
import { eventPatternLabel } from '@/app/home/components/event-patterns/event-pattern-groups';
import { backendClient } from '@/app/infra/http';
import type {
  PluginProcessorBinding,
  WorkflowSummary,
} from '@/app/infra/entities/api';

export const isListener = (binding: PluginProcessorBinding) =>
  binding.kind === 'workflow';

/** Workflows that also get this bot's events, next to whatever answers them. */
export default function WorkflowListeners({
  value,
  onChange,
}: {
  /** All subscriptions of the bot; only workflows are shown here. */
  value: PluginProcessorBinding[];
  onChange: (value: PluginProcessorBinding[]) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [workflows, setWorkflows] = useState<WorkflowSummary[]>([]);
  useEffect(() => {
    backendClient
      .getWorkflows()
      .then((result) => setWorkflows(result.workflows))
      .catch(() => setWorkflows([]));
  }, []);
  const listeners = value.filter(isListener);
  const free = workflows.filter(
    (item) => !listeners.some((entry) => entry.processor_uuid === item.uuid),
  );
  const replace = (uuid: string, next?: PluginProcessorBinding) =>
    onChange(
      value.flatMap((item) =>
        item.processor_uuid === uuid ? (next ? [next] : []) : [item],
      ),
    );
  return (
    <div className="space-y-3" data-testid="workflow-listeners">
      {listeners.map((binding) => {
        const workflow = workflows.find(
          (item) => item.uuid === binding.processor_uuid,
        );
        const name = workflow?.name ?? t('workflows.listeners.missing');
        return (
          <Card
            key={binding.processor_uuid}
            className="gap-0 rounded-lg py-0 shadow-none"
          >
            <CardContent className="flex items-center gap-3 p-3">
              <span className="flex size-9 shrink-0 items-center justify-center rounded-lg border bg-muted text-lg">
                {workflow?.emoji || '🔄'}
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium">{name}</span>
                <span className="block truncate text-xs text-muted-foreground">
                  {(workflow?.event_patterns ?? [])
                    .map((pattern) => eventPatternLabel(pattern, t))
                    .join(' · ')}
                </span>
              </span>
              <Button asChild variant="ghost" size="icon" className="size-8">
                <Link
                  to={`/home/workflows?id=${binding.processor_uuid}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label={t('workflows.listeners.edit', { name })}
                >
                  <Settings2 className="size-4" />
                </Link>
              </Button>
              <Switch
                aria-label={t('workflows.listeners.enable', { name })}
                checked={binding.enabled}
                onCheckedChange={(enabled) =>
                  replace(binding.processor_uuid, { ...binding, enabled })
                }
              />
              <Button
                type="button"
                size="icon"
                variant="ghost"
                className="size-8"
                aria-label={t('workflows.listeners.remove', { name })}
                onClick={() => replace(binding.processor_uuid)}
              >
                <X className="size-4" />
              </Button>
            </CardContent>
          </Card>
        );
      })}
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="w-full border-dashed"
          >
            <Plus className="size-4" />
            {t('workflows.listeners.add')}
          </Button>
        </PopoverTrigger>
        <PopoverContent className="w-72 p-0" align="start">
          <ProcessorCommand
            value=""
            groups={[
              {
                heading: t('workflows.title'),
                items: free
                  .filter((item) => item.uuid)
                  .map((item) => ({
                    value: item.uuid!,
                    kind: 'workflow' as const,
                    name: item.name,
                    emoji: item.emoji,
                  })),
              },
            ]}
            onSelect={(uuid) => {
              setOpen(false);
              onChange([
                ...value,
                { processor_uuid: uuid, kind: 'workflow', enabled: true },
              ]);
            }}
          />
        </PopoverContent>
      </Popover>
    </div>
  );
}
