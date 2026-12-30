import './run-list.css';
import React, { useContext } from 'react';
import {
  Bot,
  Network,
  Workflow,
  Puzzle,
  CircleDashed,
  ShieldAlert,
  SquareTerminal,
  Send,
  Webhook,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { Badge } from '@/components/ui/badge';
import type { ExecutionRow } from '@/app/infra/entities/api/monitoring-executions';
import { eventPatternLabel } from '@/app/home/components/event-patterns/event-pattern-groups';
import { formatRunDuration } from '@/app/home/agents/components/processor-run-timing';
import { formatDateTime } from '../../utils/dateUtils';
import { SidebarDataContext } from '@/app/home/components/home-sidebar/sidebarDataStore';
import { HttpStatusBadge } from './WebhookRequestView';

import { uiLocale } from '@/i18n/locale';
interface ExecutionTableProps {
  rows: ExecutionRow[];
  selectedId?: string | null;
  onSelect: (row: ExecutionRow) => void;
}

const STATUS_GROUPS = [
  'completed',
  'failed',
  'running',
  'queued',
  'cancelled',
  'ignored',
  'denied',
];

export function executionStatusLabel(row: ExecutionRow, t: TFunction): string {
  if (STATUS_GROUPS.includes(row.status_group)) {
    return t(`monitoring.execution.status.${row.status_group}`);
  }
  return row.status;
}

export function executionStatusVariant(
  statusGroup: string,
): 'default' | 'secondary' | 'destructive' | 'outline' {
  if (statusGroup === 'failed') return 'destructive';
  if (statusGroup === 'ignored' || statusGroup === 'queued') return 'secondary';
  return 'outline';
}

const KIND_GROUPS = [
  'agent',
  'pipeline',
  'workflow',
  'processor',
  'event_processor',
  'event',
];

/** A public request to a plugin's Webhook component. */
export function isWebhookExecution(row: ExecutionRow): boolean {
  return row.source === 'event' && !!row.webhook;
}

export function executionKindLabel(row: ExecutionRow, t: TFunction): string {
  if (isWebhookExecution(row))
    return t('monitoring.execution.webhook.kindWebhook');
  if (row.proactive_send)
    return t('monitoring.execution.webhook.kindProactive');
  if (KIND_GROUPS.includes(row.target_kind)) {
    if (row.target_kind === 'event_processor')
      return t('monitoring.execution.kind.processor');
    if (row.target_kind === 'workflow') return t('workflows.title');
    if (row.target_kind === 'event' && workflowHandlerId(row.handled_by))
      return t('workflows.title');
    if (row.target_kind === 'event')
      return row.handling && row.handling !== 'ai'
        ? t(`monitoring.execution.handling.${row.handling}`)
        : t('monitoring.unified.unhandled');
    return t(`monitoring.execution.kind.${row.target_kind}`);
  }
  return row.target_kind;
}

/**
 * Name of an ingress event that started no processor: the command, policy
 * rule or plugin that handled it, else "not handled".
 */
export function eventRowTitle(
  row: ExecutionRow,
  t: TFunction,
  workflowName?: (uuid: string) => string | undefined,
): string {
  if (row.webhook) {
    return [row.webhook.plugin, row.webhook.webhook_name]
      .filter(Boolean)
      .join(' · ');
  }
  const workflow = workflowHandlerId(row.handled_by);
  if (workflow) return workflowName?.(workflow) || t('workflows.title');
  if (row.handling === 'command' && row.command_name)
    return `/${row.command_name}`;
  if (row.handling === 'policy' && row.policy_item)
    return policyItemLabel(row.policy_item, t);
  if (row.handling === 'plugin') {
    const plugin = pluginHandlerName(row.handled_by);
    if (plugin && plugin !== 'unknown') return plugin;
  }
  return t('monitoring.unified.unhandled');
}

// `workflow:<uuid>` when a bot route delivered the message to a Workflow.
export function workflowHandlerId(
  handledBy: string | null | undefined,
): string | null {
  if (!handledBy || !handledBy.startsWith('workflow:')) return null;
  return handledBy.slice('workflow:'.length) || null;
}

// Resolves Workflow names from the sidebar list; Workflow runs have no
// processor row, so the event row only carries the UUID.
export function useWorkflowName(): (uuid: string) => string | undefined {
  const sidebar = useContext(SidebarDataContext);
  return (uuid) =>
    sidebar?.pipelines.find(
      (item) => item.kind === 'workflow' && item.id === uuid,
    )?.name;
}

const PLUGIN_BADGE =
  'bg-violet-50/70 text-violet-700 dark:bg-violet-950/30 dark:text-violet-300';

export function ExecutionKindBadge({ row }: { row: ExecutionRow }) {
  const { t } = useTranslation();
  if (isWebhookExecution(row) || row.proactive_send) {
    const Icon = row.proactive_send ? Send : Webhook;
    return (
      <Badge
        variant="outline"
        className={`gap-1 whitespace-nowrap ${PLUGIN_BADGE}`}
        data-testid={
          row.proactive_send
            ? 'execution-kind-proactive-send'
            : 'execution-kind-webhook'
        }
      >
        <Icon className="size-3 shrink-0" aria-hidden="true" />
        {executionKindLabel(row, t)}
      </Badge>
    );
  }
  if (
    row.target_kind === 'workflow' ||
    (row.target_kind === 'event' && workflowHandlerId(row.handled_by))
  ) {
    return (
      <Badge
        variant="outline"
        className="gap-1 whitespace-nowrap bg-indigo-50/70 text-indigo-700 dark:bg-indigo-950/30 dark:text-indigo-300"
        data-testid="execution-kind-workflow"
      >
        <Network className="size-3 shrink-0" aria-hidden="true" />
        {executionKindLabel(row, t)}
      </Badge>
    );
  }
  if (row.target_kind === 'event' && row.handling && row.handling !== 'ai') {
    const Icon =
      row.handling === 'command'
        ? SquareTerminal
        : row.handling === 'policy'
          ? ShieldAlert
          : Puzzle;
    const color =
      row.handling === 'command'
        ? 'bg-sky-50/70 text-sky-700 dark:bg-sky-950/30 dark:text-sky-300'
        : row.handling === 'policy'
          ? 'bg-amber-50/70 text-amber-700 dark:bg-amber-950/30 dark:text-amber-300'
          : 'bg-violet-50/70 text-violet-700 dark:bg-violet-950/30 dark:text-violet-300';
    return (
      <Badge variant="outline" className={`gap-1 whitespace-nowrap ${color}`}>
        <Icon className="size-3 shrink-0" aria-hidden="true" />
        {executionKindLabel(row, t)}
      </Badge>
    );
  }
  const Icon =
    row.target_kind === 'pipeline'
      ? Workflow
      : row.target_kind === 'agent'
        ? Bot
        : ['processor', 'event_processor'].includes(row.target_kind)
          ? Puzzle
          : CircleDashed;
  const color =
    row.target_kind === 'pipeline'
      ? 'bg-blue-50/70 text-blue-700 dark:bg-blue-950/30 dark:text-blue-300'
      : row.target_kind === 'agent'
        ? 'bg-emerald-50/70 text-emerald-700 dark:bg-emerald-950/30 dark:text-emerald-300'
        : ['processor', 'event_processor'].includes(row.target_kind)
          ? 'bg-amber-50/70 text-amber-700 dark:bg-amber-950/30 dark:text-amber-300'
          : 'bg-muted/40 text-muted-foreground';
  return (
    <Badge variant="outline" className={`gap-1 whitespace-nowrap ${color}`}>
      <Icon className="size-3 shrink-0" aria-hidden="true" />
      {executionKindLabel(row, t)}
    </Badge>
  );
}

export function executionTargetLabel(row: ExecutionRow, t: TFunction): string {
  if (isWebhookExecution(row)) return t('monitoring.execution.webhook.trigger');
  if (row.proactive_send)
    return t('monitoring.execution.webhook.proactiveTrigger');
  if (row.source !== 'pipeline') {
    return eventPatternLabel(row.title, t);
  }
  const title = row.title ?? '';
  return title.length > 48 ? `${title.slice(0, 48)}…` : title;
}

// The processor the row ran: the Agent or Pipeline that handled it. A run whose
// Agent was deleted still names the Runner that executed it.
export function executionProcessorLabel(row: ExecutionRow): string {
  if (row.proactive_send) return pluginHandlerName(row.handled_by) || '—';
  return row.target_name || row.runner_id || row.target_id || '—';
}

// `plugin:<author>/<name>` when a plugin took the message over from the
// pipeline (prevent_default) and replied itself; null otherwise.
export function pluginHandlerName(
  handledBy: string | null | undefined,
): string | null {
  if (!handledBy || !handledBy.startsWith('plugin:')) return null;
  return handledBy.slice('plugin:'.length);
}

// `filtered:<StageName>` when a pipeline rule (access control, group respond
// rules, content filter, rate limit) dropped the message; null otherwise.
export function filteredStageName(
  handledBy: string | null | undefined,
): string | null {
  if (!handledBy || !handledBy.startsWith('filtered:')) return null;
  return handledBy.slice('filtered:'.length);
}

function FilteredStageBadge({ stage }: { stage: string }) {
  const { t } = useTranslation();
  const label = t(`monitoring.execution.filterStages.${stage}`, {
    defaultValue: stage,
  });
  return (
    <Badge
      variant="outline"
      title={stage}
      className="whitespace-nowrap bg-amber-50/70 text-amber-700 dark:bg-amber-950/30 dark:text-amber-300"
    >
      {stage
        ? t('monitoring.execution.filteredByStage', { stage: label })
        : t('monitoring.execution.filteredByUnknownStage')}
    </Badge>
  );
}

export function PluginHandledBadge({
  handledBy,
  hook,
}: {
  handledBy: string | null | undefined;
  hook?: string | null;
}) {
  const { t } = useTranslation();
  const stage = filteredStageName(handledBy);
  if (stage !== null) return <FilteredStageBadge stage={stage} />;
  if (handledBy === 'command' || handledBy?.startsWith('command:')) {
    return (
      <Badge variant="outline" className={COMMAND_BADGE}>
        {t('monitoring.execution.webhook.commandReply')}
      </Badge>
    );
  }
  const plugin = pluginHandlerName(handledBy);
  if (plugin === null) return null;
  const name =
    plugin === 'unknown'
      ? t('monitoring.execution.handledByUnknownPlugin')
      : t('monitoring.execution.handledByPlugin', { plugin });
  return (
    <Badge
      variant="outline"
      title={hook ?? undefined}
      className="whitespace-nowrap bg-violet-50/70 text-violet-700 dark:bg-violet-950/30 dark:text-violet-300"
    >
      {hook
        ? t('monitoring.execution.badges.pluginIntercepted', {
            plugin: plugin === 'unknown' ? '?' : plugin,
            hook,
          })
        : name}
    </Badge>
  );
}

/** Localized name of a message policy rule (`rate-limit`, ...). */
export function policyItemLabel(
  item: string | null | undefined,
  t: TFunction,
): string {
  if (!item) return '';
  return t(`monitoring.execution.policyItems.${item}`, { defaultValue: item });
}

const POLICY_BADGE =
  'whitespace-nowrap bg-amber-50/70 text-amber-700 dark:bg-amber-950/30 dark:text-amber-300';
const COMMAND_BADGE =
  'whitespace-nowrap bg-sky-50/70 text-sky-700 dark:bg-sky-950/30 dark:text-sky-300';
const DENIED_BADGE =
  'whitespace-nowrap bg-red-50/70 text-red-700 dark:bg-red-950/30 dark:text-red-300';

/**
 * How the bot handled the message: system/plugin command, permission denial,
 * message policy drop or plugin interception. AI handling has no badge.
 */
export function ExecutionHandlingBadge({ row }: { row: ExecutionRow }) {
  const { t } = useTranslation();
  if (row.webhook) {
    return <HttpStatusBadge status={row.webhook.response_status} />;
  }
  if (row.handling === 'policy' && (row.policy_item || row.policy_layer)) {
    return (
      <Badge
        variant="outline"
        className={POLICY_BADGE}
        title={
          row.policy_layer
            ? t(`monitoring.execution.policyLayer.${row.policy_layer}`, {
                defaultValue: row.policy_layer,
              })
            : undefined
        }
        data-testid="execution-badge-policy"
      >
        {row.policy_item
          ? t('monitoring.execution.badges.policyBlocked', {
              item: policyItemLabel(row.policy_item, t),
            })
          : t('monitoring.execution.badges.policyBlockedUnknown')}
      </Badge>
    );
  }
  if (row.handling === 'command') {
    if (row.command_denied) {
      return (
        <Badge
          variant="outline"
          className={DENIED_BADGE}
          title={row.command_name ? `/${row.command_name}` : undefined}
          data-testid="execution-badge-denied"
        >
          {t('monitoring.execution.badges.commandDenied')}
        </Badge>
      );
    }
    return (
      <Badge
        variant="outline"
        className={COMMAND_BADGE}
        data-testid="execution-badge-command"
      >
        {row.command_kind === 'processor'
          ? t('monitoring.execution.badges.commandProcessor')
          : row.command_kind === 'builtin'
            ? t('monitoring.execution.badges.builtinCommand', {
                name: row.command_name ?? '',
              })
            : t('monitoring.execution.badges.pluginCommand', {
                name: row.command_name ?? '',
              })}
      </Badge>
    );
  }
  return <PluginHandledBadge handledBy={row.handled_by} hook={row.hook} />;
}

export default function ExecutionTable({
  rows,
  selectedId,
  onSelect,
}: ExecutionTableProps) {
  const { t } = useTranslation();
  const workflowName = useWorkflowName();

  return (
    // The page hands this table a fixed-height region: the table's own scroll
    // container takes that height so the header stays sticky while rows scroll
    // under it.
    <div
      data-testid="run-list"
      className="run-list flex h-full min-h-0 flex-col overflow-hidden rounded-xl"
    >
      <Table containerClassName="min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:auto]">
        <TableHeader className="bg-muted sticky top-0 z-10">
          <TableRow>
            <TableHead className="run-time">
              {t('monitoring.execution.columns.time')}
            </TableHead>
            <TableHead className="run-target">
              {t('monitoring.execution.columns.target')}
            </TableHead>
            <TableHead>{t('monitoring.unified.inputs')}</TableHead>
            <TableHead className="run-status">
              {t('monitoring.execution.columns.status')}
            </TableHead>
            <TableHead className="run-duration text-right">
              {t('monitoring.execution.columns.duration')}
            </TableHead>
            <TableHead className="run-tokens text-right">
              {t('monitoring.execution.columns.tokens')}
            </TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => {
            const selected = selectedId === row.id;
            const timestamp =
              row.created_at_ms == null
                ? null
                : formatDateTime(new Date(row.created_at_ms));
            const trigger = executionTargetLabel(row, t);
            const message = row.input_preview || trigger || '—';
            const target =
              row.source === 'event'
                ? eventRowTitle(row, t, workflowName)
                : executionProcessorLabel(row);
            return (
              <TableRow
                key={`${row.source}-${row.id}`}
                role="button"
                tabIndex={0}
                aria-pressed={selected}
                data-state={selected ? 'selected' : undefined}
                className="cursor-pointer data-[state=selected]:bg-(--lb-selection)"
                onClick={() => onSelect(row)}
                onKeyDown={(
                  event: React.KeyboardEvent<HTMLTableRowElement>,
                ) => {
                  if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    onSelect(row);
                  }
                }}
              >
                <TableCell className="run-time text-[13px] tabular-nums text-muted-foreground">
                  {timestamp ?? '—'}
                </TableCell>
                <TableCell className="run-target">
                  <div className="flex min-w-0 flex-col gap-1">
                    <div className="flex min-w-0 items-center gap-2">
                      <ExecutionKindBadge row={row} />
                      <span className="truncate font-medium" title={target}>
                        {target}
                      </span>
                    </div>
                    {trigger && message !== trigger && (
                      <span
                        className="truncate text-xs text-muted-foreground"
                        title={trigger}
                      >
                        {t('monitoring.execution.triggeredBy', { trigger })}
                      </span>
                    )}
                  </div>
                </TableCell>
                <TableCell className="run-input">
                  <div className="line-clamp-2 text-sm wrap-anywhere">
                    {message}
                  </div>
                  <div className="mt-1 truncate text-xs text-muted-foreground empty:hidden">
                    {[row.bot_name, row.user_name || row.user_id]
                      .filter(Boolean)
                      .join(' · ')}
                  </div>
                </TableCell>
                <TableCell className="run-status">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge status={row.status_group}>
                      {executionStatusLabel(row, t)}
                    </Badge>
                    {row.debug && (
                      <Badge status="debug">
                        {t('monitoring.execution.debug')}
                      </Badge>
                    )}
                    <ExecutionHandlingBadge row={row} />
                  </div>
                </TableCell>
                <TableCell className="run-duration text-right tabular-nums">
                  {row.duration_ms == null
                    ? '—'
                    : formatRunDuration(row.duration_ms)}
                </TableCell>
                <TableCell className="run-tokens text-right tabular-nums">
                  {row.usage?.total_tokens != null ? (
                    <>
                      {row.usage.total_tokens.toLocaleString(uiLocale())}
                      <span className="run-unit">
                        {' '}
                        {t('monitoring.execution.columns.tokens')}
                      </span>
                    </>
                  ) : (
                    '—'
                  )}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </div>
  );
}
