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
  eventPatternCovers,
  eventPatternLabel,
} from '../components/event-patterns/event-pattern-groups';
import { boundProcessorIds } from './bound-processors';
import { routeConditionSummary } from './components/bot-form/message-policy';
import {
  findRouteConflicts,
  orderedRoutes,
} from './components/bot-form/route-order';

const processorTypes = {
  pipeline: ['agents.kindBadgePipeline', MessagesSquare],
  agent: ['agents.kindBadgeAgent', AgentIcon],
  workflow: ['workflows.title', Network],
  event_processor: ['agents.eventProcessor.type', Puzzle],
  command_processor: ['agents.commandProcessor.type', SquareTerminal],
} as const;
const previewLimit = 4;

function condition(binding: EventBinding, afterMessage: boolean, t: TFunction) {
  const event = binding.event_pattern;
  const filters = binding.filters ?? [];
  if (event !== 'message.received') {
    const label = eventPatternLabel(event, t);
    return filters.length
      ? label + ' · ' + routeConditionSummary(binding, t)
      : label;
  }
  if (!filters.length)
    return t(
      afterMessage ? 'botBindings.otherMessages' : 'bots.routeSummary.always',
    );
  return filters
    .map((filter) => {
      if (filter.field === 'message_text' && typeof filter.value === 'string') {
        if (filter.operator === 'contains')
          return t('botBindings.contains', { value: filter.value });
        if (filter.operator === 'starts_with')
          return t('botBindings.startsWith', { value: filter.value });
      }
      if ((filter.operator ?? 'eq') === 'eq') {
        if (filter.field === 'chat_id')
          return t('botBindings.chatId', { value: String(filter.value) });
        if (filter.field === 'chat_type' && filter.value === 'group')
          return t('bots.sessionTypeGroup');
        if (filter.field === 'chat_type' && filter.value === 'person')
          return t('bots.sessionTypePerson');
        if (filter.field === 'is_at_bot' && filter.value === true)
          return t('botBindings.mentioned');
      }
      return routeConditionSummary({ ...binding, filters: [filter] }, t);
    })
    .join(' · ');
}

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
  blocked?: boolean;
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
  const { label, note, disabled, blocked, ruleId, position } = trigger;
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
      ) : blocked ? (
        <span className="block text-xs text-amber-700 dark:text-amber-400">
          {t('botBindings.blocked')}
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
      className="group/edit flex min-h-9 min-w-0 cursor-pointer items-center gap-2 rounded-md text-left hover:text-(--lb-link) focus-visible:outline-ring"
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
    <li className="grid grid-cols-1 items-start gap-x-6 gap-y-1 py-2.5 @lg:grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)]">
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
  const routes = useMemo(() => {
    const bindings = bot.event_bindings ?? [];
    const blocked = new Set(
      findRouteConflicts(bindings, true).map((c) => c.shadowedIndex),
    );
    let hasMessage = false;
    return orderedRoutes(bindings, true).map(({ binding, index }, position) => {
      const label = condition(
        binding,
        hasMessage && !blocked.has(index) && binding.enabled !== false,
        t,
      );
      if (
        binding.enabled !== false &&
        eventPatternCovers(binding.event_pattern, 'message.received')
      )
        hasMessage = true;
      const note = binding.description?.trim();
      return {
        binding,
        ruleId: binding.id,
        disabled: binding.enabled === false,
        position,
        label,
        note:
          note !== label &&
          note !== t('bots.routeNote.templatePerson') &&
          note !== t('bots.routeNote.templateGroup')
            ? note
            : undefined,
        blocked: blocked.has(index),
      };
    });
  }, [bot.event_bindings, t]);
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
    : Math.max(0, visible.length - previewLimit) +
      groups.reduce(
        (n, g) => n + Math.max(0, g.items.length - previewLimit),
        0,
      );
  const ready = listStatus.pipelines === 'ready';
  return (
    <section
      className="min-w-0 space-y-3"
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
        <div className="flex flex-wrap items-center gap-2">
          {dirty ? (
            <span className="text-sm text-muted-foreground">
              {t('botBindings.saved')}
            </span>
          ) : (
            <AssistantAction task="review" routing />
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
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 bg-muted px-4 py-2.5 @lg:sticky @lg:top-0 @lg:z-10 @lg:px-5">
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
              <div className="relative min-w-0 w-full @lg:ml-auto @lg:w-64">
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
                {visible
                  .slice(0, showAll ? undefined : previewLimit)
                  .map((rule) => {
                    const { binding, position, disabled } = rule;
                    return (
                      <li
                        key={binding.id || position}
                        className={cn(
                          'grid grid-cols-[1.25rem_minmax(0,1fr)] items-center gap-x-2 gap-y-0.5 py-2.5 @lg:grid-cols-[1.5rem_minmax(0,1.1fr)_1.5rem_minmax(0,1fr)] @lg:gap-x-4',
                          disabled && 'text-muted-foreground',
                        )}
                      >
                        <Rank {...rule} />
                        <TriggerLabel trigger={rule} edit={edit} />
                        <ArrowRight
                          aria-hidden
                          className="size-4 text-muted-foreground"
                        />
                        <div className="min-w-0">
                          <Destination
                            id={binding.target_uuid}
                            target={targets.get(binding.target_uuid)}
                            discard={binding.target_type === 'discard'}
                            disabled={disabled}
                          />
                        </div>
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
                    className="flex flex-wrap items-start gap-x-4 gap-y-1 border-t border-border/60 px-4 py-3 first:border-t-0 @lg:px-5"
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
