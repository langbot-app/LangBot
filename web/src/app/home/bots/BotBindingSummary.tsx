import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import {
  ArrowRight,
  ArrowUpRight,
  Ban,
  Bot as AgentIcon,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  MessagesSquare,
  Network,
  Pencil,
  Puzzle,
  Search,
  SquareTerminal,
  TriangleAlert,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';
import type { Bot, EventBinding } from '@/app/infra/entities/api';
import { AssistantAction } from '../components/assistant/AssistantAction';
import {
  useSidebarData,
  type SidebarEntityItem,
} from '../components/home-sidebar/SidebarDataContext';
import {
  processorEventCompatibility,
  eventPatternLabel,
} from '../components/event-patterns/event-pattern-groups';
import {
  groupReplySummary,
  resolveRoutePolicy,
} from './components/bot-form/message-policy';
import { RouteDryRunDialog } from './components/bot-form/RouteDryRunDialog';
import { boundProcessorIds, describeRoutes } from './bound-processors';

const processorTypes = {
  pipeline: ['agents.kindBadgePipeline', MessagesSquare],
  agent: ['agents.kindBadgeAgent', AgentIcon],
  workflow: ['workflows.title', Network],
  event_processor: ['agents.eventProcessor.type', Puzzle],
  command_processor: ['agents.commandProcessor.type', SquareTerminal],
} as const;
const previewLimit = 4;

function listenerSummary(
  patterns: string[] | undefined,
  supported: string[] | undefined,
  t: TFunction,
) {
  if (!patterns?.length || !supported) return;
  const { matchingEvents } = processorEventCompatibility(patterns, supported);
  if (!matchingEvents.length) return t('botBindings.unsupported');
  if (patterns.includes('*')) return eventPatternLabel('*', t);
  return matchingEvents.map((event) => eventPatternLabel(event, t)).join(' · ');
}

function Destination({
  target,
  id,
  discard,
  disabled,
}: {
  target?: SidebarEntityItem;
  id: string;
  discard?: boolean;
  disabled: boolean;
}) {
  const { t } = useTranslation();
  if (discard)
    return (
      <span className="inline-flex items-center gap-2 text-sm text-muted-foreground">
        <Ban className="size-4" />
        {t('bots.targetDiscard')}
      </span>
    );
  if (!target?.kind)
    return (
      <span
        className="inline-flex min-w-0 items-center gap-2 text-sm text-amber-700 dark:text-amber-400"
        title={id}
      >
        <TriangleAlert className="size-4 shrink-0" />
        {t(id ? 'botBindings.missing' : 'bots.routeCard.noTarget')}
      </span>
    );
  const [kind, Icon] = processorTypes[target.kind];
  const url =
    (target.kind === 'workflow' ? '/home/workflows' : '/home/agents') +
    '?id=' +
    encodeURIComponent(target.id);
  return (
    <Link
      to={url}
      className="group/link inline-flex min-h-9 max-w-full items-center gap-2 rounded-lg text-sm outline-none hover:text-(--lb-link) focus-visible:ring-2 focus-visible:ring-ring"
    >
      <span
        aria-hidden
        className={cn(
          'grid size-7 shrink-0 place-items-center rounded-lg bg-muted text-muted-foreground',
          !disabled && 'bg-(--lb-selection) text-(--lb-link)',
        )}
      >
        {target.emoji || <Icon className="size-4" />}
      </span>
      <span className="min-w-0 flex flex-wrap items-baseline gap-x-2">
        <span className="font-medium wrap-anywhere">{target.name}</span>
        <span className="text-xs text-muted-foreground">{t(kind)}</span>
      </span>
      <ArrowUpRight
        className="size-3.5 shrink-0 text-muted-foreground group-hover/link:text-(--lb-link)"
        aria-hidden
      />
    </Link>
  );
}

interface Props {
  bot: Bot;
  supportedEvents?: string[];
  canManage: boolean;
  dirty: boolean;
  open: (tab: string, section?: 'routes' | 'plugins', ruleId?: string) => void;
}

interface Trigger {
  label: string;
  note?: string;
  disabled: boolean;
  blockedBy?: number;
  position?: number;
  ruleId?: string;
}

function TriggerLabel({
  trigger,
  edit,
}: {
  trigger: Trigger;
  edit?: Props['open'];
}) {
  const { t } = useTranslation();
  const { label, note, disabled, blockedBy, ruleId, position } = trigger;
  const content = (
    <span className="min-w-0 space-y-0.5 wrap-anywhere">
      <span className="block text-sm font-medium">{label}</span>
      {note && (
        <span className="block text-xs text-muted-foreground">{note}</span>
      )}
      {disabled ? (
        <span className="block text-xs text-muted-foreground">
          {t('bots.disabledBindings')}
        </span>
      ) : blockedBy ? (
        <span className="block text-xs text-amber-700 dark:text-amber-400">
          {t('botBindings.blocked')} ·{' '}
          {t('bots.dryRunRuleIndex', { index: blockedBy })}
        </span>
      ) : null}
    </span>
  );
  const subscription = position === undefined;
  if (!edit || (!ruleId && !subscription)) return content;
  const action = t(
    subscription ? 'bots.routingTabs.plugins' : 'bots.routeCard.edit',
  );
  return (
    <button
      type="button"
      onClick={() =>
        edit('advanced', subscription ? 'plugins' : 'routes', ruleId)
      }
      title={action}
      className="group/edit flex min-h-9 min-w-0 w-fit max-w-full cursor-pointer items-center gap-2 rounded-md text-left hover:text-(--lb-link) focus-visible:outline-ring"
    >
      {content}
      <span className="sr-only">{action}</span>
      <Pencil
        className="size-3.5 shrink-0 text-muted-foreground opacity-0 group-focus-visible/edit:opacity-100 group-hover/edit:opacity-100 pointer-coarse:opacity-100"
        aria-hidden
      />
    </button>
  );
}

function Rank({ position, disabled }: Trigger) {
  return (
    <span
      aria-hidden
      className="text-xs font-medium tabular-nums text-muted-foreground"
    >
      {disabled || position === undefined
        ? '–'
        : String(position + 1).padStart(2, '0')}
    </span>
  );
}

function ProcessorRow({
  id,
  target,
  triggers,
  edit,
  searching,
}: {
  id: string;
  target?: SidebarEntityItem;
  triggers: Trigger[];
  edit?: Props['open'];
  searching: boolean;
}) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const limit = 2;
  return (
    <li className="grid grid-cols-1 items-start gap-x-6 gap-y-1 py-1 @lg:grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)]">
      <div className="min-w-0">
        <Destination
          id={id}
          target={target}
          disabled={triggers.every((trigger) => trigger.disabled)}
        />
      </div>
      <ul className="min-w-0 space-y-1 pl-9 @lg:pl-0">
        {triggers
          .slice(0, expanded || searching ? undefined : limit)
          .map((trigger) => (
            <li
              key={trigger.position ?? trigger.label}
              className={cn(
                'flex min-h-9 items-center gap-3',
                trigger.disabled && 'text-muted-foreground',
              )}
            >
              <Rank {...trigger} />
              <TriggerLabel trigger={trigger} edit={edit} />
            </li>
          ))}
        {triggers.length > limit && !searching && (
          <li>
            <button
              type="button"
              aria-expanded={expanded}
              className="min-h-8 cursor-pointer rounded-md text-sm text-(--lb-link) hover:underline focus-visible:outline-ring"
              onClick={() => setExpanded(!expanded)}
            >
              {expanded
                ? t('bots.collapse')
                : t('botBindings.more', { count: triggers.length - limit })}
            </button>
          </li>
        )}
      </ul>
    </li>
  );
}

interface Rule extends Trigger {
  binding: EventBinding;
  position: number;
}

const rowLayout =
  'grid grid-cols-[1.25rem_minmax(0,1fr)] items-center gap-x-2 py-1 @lg:grid-cols-[1.5rem_minmax(0,0.82fr)_1.5rem_minmax(0,1fr)] @lg:gap-x-3';

function RuleRow({
  rule,
  target,
  edit,
}: {
  rule: Rule;
  target?: SidebarEntityItem;
  edit?: Props['open'];
}) {
  const { binding, disabled } = rule;
  return (
    <li
      className={cn(
        rowLayout,
        (disabled || rule.blockedBy) && 'text-muted-foreground',
      )}
    >
      <Rank {...rule} />
      <TriggerLabel trigger={rule} edit={edit} />
      <ArrowRight aria-hidden className="size-4 text-muted-foreground" />
      <div className="min-w-0">
        <Destination
          id={binding.target_uuid}
          target={target}
          discard={binding.target_type === 'discard'}
          disabled={disabled || !!rule.blockedBy}
        />
      </div>
    </li>
  );
}

// Only fold an uninterrupted set of exact group destinations. Never move a
// fallback, hide a conflict or infer that a keyword belongs to every group.
function isGroupDestination({ binding, disabled, blockedBy }: Rule) {
  const filters = binding.filters ?? [];
  return (
    !disabled &&
    !blockedBy &&
    binding.event_pattern === 'message.received' &&
    binding.target_type !== 'discard' &&
    !!binding.target_uuid &&
    filters.length === 2 &&
    filters.every((f) => (f.operator ?? 'eq') === 'eq') &&
    filters.some((f) => f.field === 'chat_type' && f.value === 'group') &&
    filters.some(
      (f) => f.field === 'chat_id' && f.value != null && String(f.value) !== '',
    )
  );
}
function groupRoutes(
  rules: Rule[],
  searching: boolean,
  targets: Map<string, SidebarEntityItem>,
) {
  const groups: Rule[][] = [];
  for (let i = 0; i < rules.length;) {
    let end = i;
    if (!searching)
      while (
        end < rules.length &&
        isGroupDestination(rules[end]) &&
        targets.has(rules[end].binding.target_uuid)
      )
        end++;
    if (end - i >= 4) {
      groups.push(rules.slice(i, end));
      i = end;
    } else groups.push([rules[i++]]);
  }
  return groups;
}

/** This is a read of the saved bot, independent of open editor drafts. */
export default function BotBindingSummary({
  bot,
  supportedEvents,
  canManage,
  dirty,
  open,
}: Props) {
  const { t } = useTranslation();
  const { pipelines, listStatus, refreshPipelines } = useSidebarData();
  const [view, setView] = useState('byRule');
  const [query, setQuery] = useState('');
  const [expanded, setExpanded] = useState(false);
  const targets = useMemo(
    () => new Map(pipelines.map((p) => [p.id, p])),
    [pipelines],
  );
  const count = boundProcessorIds(bot).length;
  const search = query.trim().toLocaleLowerCase();
  const matches = (
    target: SidebarEntityItem | undefined,
    ...fields: (string | undefined)[]
  ) =>
    !search ||
    [
      target?.name,
      target?.kind && t(processorTypes[target.kind][0]),
      ...fields,
    ].some((text) => text?.toLocaleLowerCase().includes(search));
  const routes = useMemo(
    () => describeRoutes(bot.event_bindings ?? [], t),
    [bot.event_bindings, t],
  );
  const visible = routes.filter(({ binding, label, note }) =>
    matches(
      binding.target_type === 'discard'
        ? undefined
        : targets.get(binding.target_uuid),
      label,
      note,
      binding.target_type === 'discard' ? t('bots.targetDiscard') : undefined,
    ),
  );
  const selectedRule = search && visible.length === 1 ? visible[0] : undefined;
  const selectedGroup =
    selectedRule && isGroupDestination(selectedRule)
      ? selectedRule.binding
      : undefined;
  const selectedPolicy =
    selectedGroup &&
    resolveRoutePolicy(bot.message_policy, selectedGroup.policy).trigger?.[
      'group-respond-rules'
    ];
  if (selectedPolicy?.enabled === true) {
    visible[0] = {
      ...visible[0],
      note: [visible[0].note, groupReplySummary(selectedPolicy, t).groupSummary]
        .filter(Boolean)
        .join(' · '),
    };
  }
  const groups = [
    {
      id: 'commands',
      label: t('botBindings.commands'),
      items: bot.command_settings?.processors ?? [],
    },
    {
      id: 'parallel',
      label: t('botBindings.parallel'),
      items: bot.plugin_processors ?? [],
    },
  ].map((group) => ({
    ...group,
    items: group.items
      .map((item) => {
        const target = targets.get(item.processor_uuid);
        const events =
          group.id === 'parallel' ? target?.eventPatterns : undefined;
        return {
          id: item.processor_uuid,
          target,
          label: group.label,
          note: listenerSummary(events, supportedEvents, t),
          disabled:
            item.enabled === false ||
            (group.id === 'commands' &&
              bot.command_settings?.enabled === false),
        };
      })
      .filter((item) => matches(item.target, group.label, item.note)),
  }));
  const searchable =
    routes.length +
      (bot.plugin_processors?.length ?? 0) +
      (bot.command_settings?.processors?.length ?? 0) >
    previewLimit;
  const switchable = searchable && count > 1 && routes.length > 0;
  const byProcessor = switchable && view === 'byProcessor';
  const directory = new Map<string, Trigger[]>();
  if (byProcessor) {
    const add = (id: string, trigger: Trigger) => {
      if (!id) return;
      const items = directory.get(id) ?? [];
      items.push(trigger);
      directory.set(id, items);
    };
    for (const rule of visible) {
      if (rule.binding.target_type !== 'discard')
        add(rule.binding.target_uuid, rule);
    }
    for (const group of groups) {
      for (const item of group.items) add(item.id, item);
    }
  }
  const edit = canManage && !dirty ? open : undefined;
  const showAll = expanded || !!search;
  const empty = byProcessor
    ? !directory.size
    : !visible.length && !groups.some((g) => g.items.length);
  const hidden = byProcessor
    ? 0
    : groups.reduce(
        (n, g) => n + Math.max(0, g.items.length - previewLimit),
        0,
      );
  const ready = listStatus.pipelines === 'ready';
  return (
    <section
      className="min-w-0 space-y-2"
      data-testid="bot-bindings"
      aria-label={t('botBindings.title')}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h2 className="text-base font-semibold">{t('botBindings.title')}</h2>
          {count > 0 && (
            <span className="text-sm text-muted-foreground">
              {t('botBindings.count', { count })}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 @max-sm:w-full @max-sm:[&>button]:grow @max-sm:[&>button]:px-2 @max-sm:[&>button]:text-xs">
          {dirty ? (
            <span className="text-sm text-muted-foreground">
              {t('botBindings.saved')}
            </span>
          ) : (
            <AssistantAction task="review" routing />
          )}
          {!dirty && routes.length > 0 && bot.uuid && (
            <RouteDryRunDialog
              saved
              initialGroupId={
                selectedGroup
                  ? String(
                      selectedGroup.filters?.find((f) => f.field === 'chat_id')
                        ?.value,
                    )
                  : undefined
              }
              botPolicy={bot.message_policy}
              resolveName={(id) => targets.get(id)?.name}
              botId={bot.uuid}
              bindings={bot.event_bindings ?? []}
              eventOptions={
                supportedEvents?.length ? supportedEvents : ['message.received']
              }
            />
          )}
          {canManage && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() =>
                open('advanced', routes.length ? 'routes' : 'plugins')
              }
            >
              {routes.length
                ? t('botBindings.manage')
                : t('bots.routingTabs.plugins')}
              <ArrowRight />
            </Button>
          )}
        </div>
      </div>
      <div className="overflow-clip rounded-(--lb-radius-card) border bg-card">
        {(searchable || routes.length > 1) && (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2 bg-muted px-3 py-2 @lg:sticky @lg:top-0 @lg:z-10 @lg:px-4">
            {switchable && (
              <ToggleGroup
                type="single"
                size="sm"
                spacing={1}
                aria-label={t('botBindings.title')}
                className="max-w-full bg-foreground/5 p-0.5"
                value={view}
                onValueChange={(value) => {
                  if (value) setView(value);
                }}
              >
                {(['byRule', 'byProcessor'] as const).map((key) => (
                  <ToggleGroupItem
                    key={key}
                    value={key}
                    className="h-auto min-h-8 shrink px-2.5 text-xs whitespace-normal wrap-anywhere text-muted-foreground data-[state=on]:bg-card data-[state=on]:shadow-sm @lg:text-sm"
                  >
                    {t('botBindings.' + key)}
                  </ToggleGroupItem>
                ))}
              </ToggleGroup>
            )}
            {routes.length > 1 && !byProcessor && (
              <p className="text-sm text-muted-foreground">
                {t('botBindings.ordered')}
              </p>
            )}
            {searchable && (
              <div className="relative min-w-0 w-full @lg:ml-auto @lg:w-52 @4xl:w-60">
                <Search
                  aria-hidden
                  className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
                />
                <Input
                  className="h-8 bg-card pl-9 text-sm"
                  type="search"
                  aria-label={t('botBindings.search')}
                  placeholder={t('botBindings.search')}
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </div>
            )}
          </div>
        )}
        {!ready && count > 0 ? (
          <div
            role="status"
            className="flex items-center gap-3 p-5 text-sm text-muted-foreground"
          >
            {listStatus.pipelines === 'loading' ? (
              t('common.loading')
            ) : (
              <>
                {t('common.loadFailedTitle')}
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={refreshPipelines}
                >
                  {t('common.retry')}
                </Button>
              </>
            )}
          </div>
        ) : (
          <>
            {byProcessor && !empty && (
              <ul
                data-testid="binding-processors"
                className="divide-y divide-border/60 px-4 @lg:px-5"
              >
                {Array.from(directory, ([id, triggers]) => (
                  <ProcessorRow
                    key={id}
                    id={id}
                    target={targets.get(id)}
                    triggers={triggers}
                    edit={edit}
                    searching={!!search}
                  />
                ))}
              </ul>
            )}
            {!byProcessor && visible.length > 0 && (
              <ol className="divide-y divide-border/60 px-4 @lg:px-5">
                {groupRoutes(visible, !!search, targets).map((bundle) => {
                  const first = bundle[0];
                  const rows = bundle.map((rule) => (
                    <RuleRow
                      key={rule.binding.id || rule.position}
                      rule={rule}
                      target={targets.get(rule.binding.target_uuid)}
                      edit={edit}
                    />
                  ));
                  if (bundle.length === 1) return rows[0];
                  const targetIds = [
                    ...new Set(bundle.map((rule) => rule.binding.target_uuid)),
                  ];
                  const examples =
                    targetIds
                      .slice(0, 2)
                      .map((id) => targets.get(id)?.name)
                      .join(' · ') + (targetIds.length > 2 ? ' …' : '');
                  const group =
                    bot.message_policy?.trigger?.['group-respond-rules'];
                  const reply =
                    group?.enabled === true &&
                    bundle.every(
                      ({ binding }) =>
                        !binding.policy?.trigger?.['group-respond-rules'],
                    )
                      ? groupReplySummary(group, t).groupSummary
                      : null;
                  return (
                    <li key={first.ruleId || first.position}>
                      <details
                        className="group/groups"
                        data-testid="group-routes"
                      >
                        <summary
                          className={cn(
                            rowLayout,
                            'list-none cursor-pointer rounded-md hover:text-(--lb-link) focus-visible:outline-ring [&::-webkit-details-marker]:hidden',
                          )}
                        >
                          <ChevronRight
                            className="size-4 text-muted-foreground group-open/groups:rotate-90"
                            aria-hidden
                          />
                          <span className="flex min-h-9 flex-col justify-center gap-0.5 py-1 text-sm font-medium text-(--lb-link)">
                            {t('botBindings.byGroup', { count: bundle.length })}
                            {reply && (
                              <span className="text-xs font-normal text-muted-foreground wrap-anywhere">
                                {reply}
                              </span>
                            )}
                          </span>
                          <ArrowRight
                            className="size-4 text-muted-foreground"
                            aria-hidden
                          />
                          <span className="min-w-0 flex flex-wrap items-baseline gap-x-2 text-sm font-medium">
                            {targetIds.length === 1
                              ? examples
                              : t('botBindings.destinations', {
                                  count: targetIds.length,
                                })}
                            <span className="text-xs font-normal text-muted-foreground">
                              #{first.position + 1}–
                              {bundle.at(-1)!.position + 1}
                            </span>
                            {targetIds.length > 1 && (
                              <span className="mt-0.5 w-full truncate text-xs font-normal text-muted-foreground group-open/groups:hidden">
                                {examples}
                              </span>
                            )}
                          </span>
                        </summary>
                        <ol className="divide-y divide-border/60 border-t border-border/60">
                          {rows}
                        </ol>
                      </details>
                    </li>
                  );
                })}
              </ol>
            )}
            {!byProcessor &&
              groups
                .filter((group) => group.items.length)
                .map((group) => (
                  <div
                    key={group.id}
                    className="flex flex-wrap items-start gap-x-4 gap-y-1 border-t border-border/60 px-4 py-2 first:border-t-0 @lg:px-5"
                  >
                    <h3 className="flex min-h-9 items-center text-sm font-medium text-muted-foreground @lg:min-w-28">
                      {edit ? (
                        <button
                          type="button"
                          onClick={() => edit('advanced', 'plugins')}
                          className="inline-flex min-h-9 items-center gap-2 rounded-md hover:text-(--lb-link) focus-visible:outline-ring"
                        >
                          {group.label}
                          <Pencil className="size-3.5" aria-hidden />
                          <span className="sr-only">
                            {t('bots.routingTabs.plugins')}
                          </span>
                        </button>
                      ) : (
                        group.label
                      )}
                    </h3>
                    <ul className="flex min-w-0 grow basis-full flex-wrap items-start gap-x-6 gap-y-2 @lg:basis-56">
                      {group.items
                        .slice(0, showAll ? undefined : previewLimit)
                        .map((item) => {
                          const { id, target, note, disabled } = item;
                          return (
                            <li
                              key={id}
                              className="flex min-w-0 max-w-full flex-col items-start"
                            >
                              <Destination
                                id={id}
                                target={target}
                                disabled={disabled}
                              />
                              {(disabled || note) && (
                                <span className="pl-9 text-xs text-muted-foreground wrap-anywhere">
                                  {disabled ? t('bots.disabledBindings') : note}
                                </span>
                              )}
                            </li>
                          );
                        })}
                    </ul>
                  </div>
                ))}
            {empty && (
              <p
                role="status"
                className="p-5 text-center text-sm text-muted-foreground"
              >
                {t(search ? 'botBindings.noMatch' : 'bots.noEventBindings')}
              </p>
            )}
            {hidden > 0 && !search && (
              <button
                type="button"
                data-testid="more-routes"
                aria-expanded={expanded}
                onClick={() => setExpanded(!expanded)}
                className="flex min-h-10 w-full cursor-pointer items-center justify-center gap-1.5 border-t border-border/60 text-sm font-medium text-(--lb-link) hover:bg-muted focus-visible:outline-ring focus-visible:-outline-offset-2"
              >
                {expanded ? (
                  <>
                    <ChevronUp className="size-4" />
                    {t('bots.collapse')}
                  </>
                ) : (
                  <>
                    <ChevronDown className="size-4" />
                    {t('botBindings.more', { count: hidden })}
                  </>
                )}
              </button>
            )}
          </>
        )}
      </div>
    </section>
  );
}
