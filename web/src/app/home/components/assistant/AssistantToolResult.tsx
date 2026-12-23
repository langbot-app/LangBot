import { useState } from 'react';
import {
  CheckCircle2,
  ChevronDown,
  CircleAlert,
  MinusCircle,
  LoaderCircle,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { extractI18nObject } from '@/i18n/I18nProvider';
import type { I18nObject } from '@/app/infra/entities/common';
import { cn } from '@/lib/utils';

export type AssistantTool = {
  name: string;
  arguments: Record<string, unknown>;
  result: unknown;
  /** Whether it changes something. */
  write?: boolean;
  /** A write the approval mode let run without asking. */
  auto_approved?: boolean;
  /** Name of the Workspace operation it calls. */
  label?: I18nObject;
};

/** Pages a result may link to. */
export const PAGE_URL =
  /^\/home\/(agents|bots|pipelines|knowledge|workflows|monitoring|extensions|add-extension|mcp|skills)(\?(id|action)=[\w%.~-]+)?$/;

/** What a step does, in words. */
export function useToolLabel() {
  const { t } = useTranslation();
  return (tool: Omit<AssistantTool, 'result'> | undefined) => {
    const kind = tool?.arguments.kind;
    if (tool?.name === 'list_resources' && typeof kind === 'string')
      return t(`assistant.resources.${kind}`, { defaultValue: kind });
    if (tool?.label) return extractI18nObject(tool.label);
    return t(`assistant.operations.${tool?.name}`, {
      defaultValue: t('assistant.toolResult'),
    });
  };
}

/** One step, quiet until its details are asked for. */
export default function AssistantToolResult({
  tool,
  content,
  onOpen,
}: {
  tool?: AssistantTool;
  content: string;
  onOpen: (path: string) => void;
}) {
  const { t } = useTranslation();
  const toolLabel = useToolLabel();
  // A checklist is what the user follows the work by.
  const [open, setOpen] = useState(tool?.name === 'assistant_todo');
  const result = tool?.result;
  const data =
    result && typeof result === 'object' && !Array.isArray(result)
      ? (result as Record<string, unknown>)
      : {};
  const nested =
    data.result &&
    typeof data.result === 'object' &&
    !Array.isArray(data.result)
      ? (data.result as Record<string, unknown>)
      : {};
  const running = data.status === 'running';
  const failed = !!data.error && tool?.name !== 'check_workflow';
  const denied = data.status === 'denied';
  const partial = !!data.truncated;
  const Icon = running
    ? LoaderCircle
    : failed || partial
      ? CircleAlert
      : denied
        ? MinusCircle
        : CheckCircle2;
  // A draft that needs work comes back with what is wrong; that is not a failure to worry about.
  const revising = tool?.name === 'check_workflow' && data.ok === false;
  const items = Array.isArray(result)
    ? result
    : Array.isArray(data.items)
      ? data.items
      : Array.isArray(data.records)
        ? data.records
        : Array.isArray(data.results)
          ? data.results
          : Array.isArray(nested.plugins)
            ? nested.plugins
            : null;
  const todoItems =
    tool?.name === 'assistant_todo' && Array.isArray(data.items)
      ? (data.items as unknown[])
      : null;
  const total =
    typeof data.total === 'number'
      ? data.total
      : typeof nested.total === 'number'
        ? nested.total
        : items?.length;
  const label = toolLabel(tool);
  const status = running
    ? 'toolRunning'
    : failed
      ? 'failed'
      : denied
        ? 'denied'
        : partial
          ? 'partial'
          : 'completed';
  const url =
    typeof data.url === 'string' && PAGE_URL.test(data.url) ? data.url : null;
  const name =
    typeof data.name === 'string'
      ? data.name
      : typeof tool?.arguments.name === 'string'
        ? tool.arguments.name
        : null;

  return (
    <Collapsible open={open} onOpenChange={setOpen}>
      <CollapsibleTrigger asChild>
        <Button
          variant="ghost"
          size="sm"
          className="h-7 w-full justify-start gap-1.5 px-1.5 text-xs font-normal text-muted-foreground has-[>svg]:px-1.5"
        >
          <Icon
            className={cn(
              'size-3.5',
              running && 'animate-spin motion-reduce:animate-none',
              failed && 'text-destructive',
            )}
          />
          <span className="min-w-0 truncate">{label}</span>
          {tool?.auto_approved && (
            <Badge
              variant="outline"
              className="ml-auto shrink-0 px-1.5 py-0 text-[11px] font-normal"
              title={t('assistant.approvalMode.autoApprovedHint')}
            >
              {t('assistant.approvalMode.autoApproved')}
            </Badge>
          )}
          <Badge
            variant={failed ? 'destructive' : 'secondary'}
            className={cn(
              'px-1.5 py-0 text-[11px] font-normal',
              !tool?.auto_approved && 'ml-auto',
            )}
          >
            {tool && t(`assistant.${status}`)}
          </Badge>
          <ChevronDown
            className={cn(
              'size-3.5 transition-transform',
              open && 'rotate-180',
            )}
          />
        </Button>
      </CollapsibleTrigger>
      <CollapsibleContent className="space-y-1.5 px-1.5 pt-1 pb-2 text-xs text-muted-foreground">
        {running ? (
          <p>{t('assistant.toolRunning')}</p>
        ) : failed ? (
          <p className="text-destructive">{t('assistant.operationFailed')}</p>
        ) : denied ? (
          <p className="text-muted-foreground">
            {t('assistant.operationDenied')}
          </p>
        ) : partial ? (
          <p className="text-muted-foreground">{t('assistant.partial')}</p>
        ) : (
          <>
            {todoItems && (
              <ul className="space-y-1 text-foreground">
                {todoItems.map((item, index) => {
                  const entry =
                    item && typeof item === 'object'
                      ? (item as Record<string, unknown>)
                      : {};
                  const done = entry.status === 'completed';
                  return (
                    <li key={index} className="flex gap-2">
                      <span aria-hidden="true">
                        {done
                          ? '✓'
                          : entry.status === 'blocked'
                            ? '!'
                            : entry.status === 'in_progress'
                              ? '→'
                              : '○'}
                      </span>
                      <span
                        className={cn(
                          done && 'text-muted-foreground line-through',
                        )}
                      >
                        {String(entry.title || '—')}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}
            {total !== undefined && !todoItems && (
              <p>{t('assistant.found', { count: total })}</p>
            )}
            {revising && <p>{t('assistant.workflow.revising')}</p>}
            {name && <p className="break-words">{name}</p>}
            {items && !todoItems && (
              <ul className="space-y-0.5 text-muted-foreground">
                {items.slice(0, 6).map((item: unknown, index: number) => {
                  const entry =
                    item && typeof item === 'object'
                      ? (item as Record<string, unknown>)
                      : {};
                  return (
                    <li key={index} className="truncate">
                      {String(
                        entry.name ||
                          entry.title ||
                          entry.summary ||
                          entry.action ||
                          entry.uuid ||
                          '—',
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
            {tool?.name === 'exec' && (
              <pre className="max-h-40 overflow-auto rounded-md border bg-background p-2 break-all whitespace-pre-wrap">
                {`$ ${String(tool.arguments.command ?? '')}`}
                {['stdout', 'stderr'].map((key) =>
                  data[key] ? `\n${String(data[key])}` : '',
                )}
              </pre>
            )}
            {url && (
              <Button
                variant="outline"
                size="sm"
                className="h-7 px-2 text-xs"
                onClick={() => onOpen(url)}
              >
                {t('assistant.openResource')}
              </Button>
            )}
          </>
        )}
        <Collapsible>
          <CollapsibleTrigger asChild>
            <Button
              variant="link"
              size="sm"
              className="h-6 px-0 text-xs text-muted-foreground"
            >
              {t('assistant.details')}
            </Button>
          </CollapsibleTrigger>
          <CollapsibleContent>
            <pre className="max-h-40 overflow-auto rounded-md border bg-background p-2 break-all whitespace-pre-wrap">
              {tool ? JSON.stringify(tool.result, null, 2) : content}
            </pre>
          </CollapsibleContent>
        </Collapsible>
      </CollapsibleContent>
    </Collapsible>
  );
}
