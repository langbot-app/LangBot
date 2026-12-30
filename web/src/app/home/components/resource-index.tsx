import { type ReactNode, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  ArrowUpRight,
  Bot,
  Clock3,
  MessagesSquare,
  Network,
  Plus,
  Puzzle,
  Search,
  SquareTerminal,
} from 'lucide-react';
import { useCurrentWorkspace } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import EntityLoadState from '@/components/EntityLoadState';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';
import { uiLocale } from '@/i18n/locale';
import { AssistantAction } from './assistant/AssistantAction';
import {
  useSidebarData,
  type SidebarEntityItem,
} from './home-sidebar/SidebarDataContext';
import { WorkspaceQuotaTooltip } from './workspace-quota/WorkspaceQuotaTooltip';
import { useWorkspaceQuotaStatus } from './workspace-quota/useWorkspaceQuotaStatus';

const resources = {
  bots: {
    title: 'bots.title',
    create: 'bots.createBot',
    icon: 'bots',
    route: '/home/bots',
    refresh: 'refreshBots',
  },
  pipelines: {
    title: 'agents.title',
    create: 'agents.create',
    icon: 'chat',
    route: '/home/agents',
    refresh: 'refreshPipelines',
  },
  knowledgeBases: {
    title: 'knowledge.title',
    create: 'knowledge.createKnowledgeBase',
    icon: 'knowledge',
    route: '/home/knowledge',
    refresh: 'refreshKnowledgeBases',
  },
} as const;

const kinds = {
  pipeline: ['agents.kindBadgePipeline', MessagesSquare],
  agent: ['agents.kindBadgeAgent', Bot],
  workflow: ['workflows.title', Network],
  event_processor: ['agents.eventProcessor.type', Puzzle],
  command_processor: ['agents.commandProcessor.type', SquareTerminal],
} as const;
type Resource = keyof typeof resources;

function ItemIcon({ item, icon }: { item: SidebarEntityItem; icon: string }) {
  const Icon = item.kind && kinds[item.kind]?.[1];
  const src = item.iconURL || '/brand/' + icon + '.svg';
  const [failed, setFailed] = useState('');
  if (item.emoji)
    return (
      <span
        className="grid size-10 shrink-0 place-items-center text-[30px]"
        aria-hidden
      >
        {item.emoji}
      </span>
    );
  if (Icon && item.kind !== 'pipeline')
    return (
      <span className="grid size-10 shrink-0 place-items-center rounded-[14px] bg-(--lb-selection) text-(--lb-link)">
        <Icon className="size-[22px]" aria-hidden />
      </span>
    );
  return (
    <img
      className="size-10 shrink-0 rounded-[12px] object-contain"
      src={failed === src ? '/brand/' + icon + '.svg' : src}
      alt=""
      onError={() => setFailed(src)}
    />
  );
}

function groupKey(resource: Resource, item: SidebarEntityItem) {
  if (resource === 'bots')
    return item.enabled ? 'bots.enableConfirmed' : 'bots.disableConfirmed';
  if (resource === 'pipelines' && item.kind) return kinds[item.kind]?.[0];
  if (item.initialized === false) return 'knowledge.page.setupRequired';
  if (item.retrievalMode) return 'knowledgeTasks.' + item.retrievalMode;
}

function linkedNames(bots: SidebarEntityItem[]) {
  const byTarget = new Map<string, string[]>();
  for (const bot of bots) {
    for (const id of bot.processorIds ?? []) {
      const names = byTarget.get(id);
      if (names) names.push(bot.name);
      else byTarget.set(id, [bot.name]);
    }
  }
  return byTarget;
}

export function ResourceIndex({
  resource,
  children,
  empty,
  createRoute,
  initialKind,
}: {
  resource: Resource;
  children?: ReactNode;
  empty?: ReactNode;
  createRoute?: string;
  initialKind?: SidebarEntityItem['kind'];
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [filter, setFilter] = useState('');
  const [group, setGroup] = useState(initialKind ? kinds[initialKind][0] : '');
  const workspace = useCurrentWorkspace();
  const canManage = workspace?.permissions.includes('resource.manage');
  const data = useSidebarData();
  const items = data[resource];
  const quota =
    useWorkspaceQuotaStatus()[
      resource === 'pipelines' ? 'processors' : resource
    ];
  const status = data.listStatus[resource];
  const { title, create, icon, route, refresh } = resources[resource];
  if (status !== 'ready') {
    return (
      <EntityLoadState
        error={status === 'error'}
        onRetry={() => void data[refresh]()}
      />
    );
  }

  // Use the workspace lists already requested by the sidebar. Do not fetch
  // every processor's configuration or every library's document list here.
  const botsFor = linkedNames(
    resource === 'pipelines' && data.listStatus.bots === 'ready'
      ? data.bots
      : [],
  );
  const processors = new Map(
    resource === 'bots' && data.listStatus.pipelines === 'ready'
      ? data.pipelines.map((item) => [item.id, item])
      : [],
  );
  const groups = new Set(
    items
      .map((item) => groupKey(resource, item))
      .filter((key): key is string => !!key),
  );
  if (initialKind) groups.add(kinds[initialKind][0]);
  const selected = groups.has(group) ? group : '';
  const workflowSelected =
    resource === 'pipelines' && selected === kinds.workflow[0];
  const query = filter.trim().toLocaleLowerCase(uiLocale());
  const matches = items.filter((item) => {
    const key = groupKey(resource, item);
    if (selected && selected !== key) return false;
    if (!query) return true;
    return [
      item.name,
      item.description,
      item.platform,
      item.engineName,
      key && t(key),
      ...(item.incoming?.event_bindings ?? []).flatMap(
        ({ filters, description }) => [
          description,
          ...(filters ?? [])
            .filter((f) => f.field === 'chat_id' || f.field === 'message_text')
            .map((f) => String(f.value ?? '')),
        ],
      ),
      ...(item.processorIds?.map((id) => processors.get(id)?.name) ?? []),
      ...(botsFor.get(item.id) ?? []),
    ].some((value) => value?.toLocaleLowerCase(uiLocale()).includes(query));
  });
  const add = canManage && (
    <WorkspaceQuotaTooltip quota={quota} resource={t(title)}>
      <Button
        className="h-auto min-h-10 max-w-full whitespace-normal"
        disabled={quota.disabled}
        onClick={() =>
          navigate(
            createRoute ??
              (workflowSelected ? '/home/workflows' : route) + '?id=new',
          )
        }
      >
        <Plus />
        {t(workflowSelected ? 'workflows.market.createFromTemplate' : create)}
      </Button>
    </WorkspaceQuotaTooltip>
  );
  const assist = canManage && !quota.disabled && (
    <AssistantAction task={resource === 'bots' ? 'build' : 'plan'} />
  );

  return (
    <section
      className="@container h-full min-h-0 overflow-y-auto overscroll-contain"
      data-resource-index={resource}
    >
      <div className="mx-auto w-full max-w-[1104px] px-1 pt-3 pb-10 @lg:px-5 @lg:pt-6">
        {(!empty || items.length > 0) && (
          <div className="mb-5 flex flex-wrap items-center justify-between gap-3">
            <h1 className="flex items-baseline gap-3 text-[26px] font-semibold tracking-tight @lg:text-[30px]">
              {t(title)}
              {items.length > 0 && (
                <span
                  aria-hidden
                  className="text-lg font-medium tabular-nums text-muted-foreground"
                >
                  {items.length}
                </span>
              )}
            </h1>
            {items.length > 0 && (
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                {assist}
                {add}
              </div>
            )}
          </div>
        )}
        {resource === 'pipelines' && items.length > 0 && (
          <p className="-mt-3 mb-5 text-sm leading-6 text-muted-foreground">
            {t('botWorkspace.roleHint')}
          </p>
        )}
        {children}
        {items.length === 0 ? (
          (empty ?? (
            <div className="mx-auto flex max-w-md flex-col items-center gap-4 py-16 text-center">
              <img
                src={'/brand/' + icon + '.svg'}
                width="56"
                height="56"
                alt=""
              />
              <h2 className="text-xl font-semibold">
                {t('workspaceUx.' + resource)}
              </h2>
              <p className="mb-2 text-sm leading-relaxed text-muted-foreground">
                {resource === 'pipelines'
                  ? t('botWorkspace.roleHint')
                  : t(
                      'sidebarGuide.steps.' +
                        (resource === 'knowledgeBases'
                          ? 'knowledge'
                          : resource) +
                        '.description',
                    )}
              </p>
              <div className="flex flex-wrap items-center justify-center gap-2">
                {add}
                {assist}
              </div>
            </div>
          ))
        ) : (
          <>
            {(groups.size > 1 || items.length > 3 || filter) && (
              <div className="mb-5 flex flex-wrap items-center justify-between gap-3">
                {groups.size > 1 && (
                  <div
                    role="group"
                    aria-label={t('monitoring.filters.title')}
                    className="flex max-w-full flex-wrap items-center gap-1"
                  >
                    {['', ...groups].map((key) => (
                      <button
                        key={key}
                        type="button"
                        aria-pressed={key === selected}
                        onClick={() => setGroup(key)}
                        className="min-h-9 cursor-pointer rounded-xl px-3 text-sm font-medium text-muted-foreground hover:bg-muted focus-visible:outline-ring aria-pressed:bg-(--lb-selection) aria-pressed:text-(--lb-link)"
                      >
                        {t(key || 'indexUx.all')}
                      </button>
                    ))}
                  </div>
                )}
                {(items.length > 3 || filter) && (
                  <div className="relative w-full @lg:w-64">
                    <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
                    <Input
                      type="search"
                      className="pl-9"
                      aria-label={t('common.search')}
                      placeholder={t('common.search')}
                      value={filter}
                      onChange={(event) => setFilter(event.target.value)}
                    />
                  </div>
                )}
              </div>
            )}
            <ul className="grid grid-cols-[repeat(auto-fill,minmax(min(100%,19rem),1fr))] gap-3 @lg:gap-4">
              {matches.map((item) => {
                const url =
                  (item.kind === 'workflow' ? '/home/workflows' : route) +
                  '?id=' +
                  encodeURIComponent(item.id);
                const label = groupKey(resource, item);
                const linked = botsFor.get(item.id);
                const detail =
                  resource === 'bots' ? item.platform : label && t(label);
                let info = item.description;
                const count = item.processorIds?.length ?? 0;
                if (resource === 'bots') {
                  const reply = item.chatId && processors.get(item.chatId);
                  if (
                    count <= 1 &&
                    reply &&
                    reply.kind === 'pipeline' &&
                    reply.name &&
                    reply.name !== item.name
                  )
                    info = t('botWorkspace.replies') + ' · ' + reply.name;
                }
                const runs =
                  resource === 'bots'
                    ? '/home/monitoring?view=records&from=bot&botId=' +
                      encodeURIComponent(item.id)
                    : resource === 'pipelines'
                      ? url + '&tab=logs'
                      : null;
                return (
                  <li
                    key={item.id}
                    className="group relative flex min-w-0 flex-col gap-3 rounded-(--lb-radius-card) bg-muted p-5 transition-colors hover:bg-(--lb-selection) has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring"
                  >
                    <div className="flex items-center gap-3">
                      <ItemIcon item={item} icon={icon} />
                      <div className="min-w-0 flex-1">
                        <Link
                          className="block truncate text-base font-semibold outline-none after:absolute after:inset-0 after:rounded-(--lb-radius-card)"
                          title={item.name}
                          to={url}
                        >
                          {item.name}
                        </Link>
                        {(detail || (resource === 'bots' && count > 1)) && (
                          <p
                            className={cn(
                              'mt-0.5 truncate text-sm text-muted-foreground',
                              item.initialized === false &&
                                'text-amber-700 dark:text-amber-400',
                            )}
                          >
                            {detail}
                            {resource === 'bots' && count > 1 && (
                              <>
                                {detail && ' · '}
                                <span>{t('botBindings.count', { count })}</span>
                              </>
                            )}
                          </p>
                        )}
                      </div>
                      <ArrowUpRight
                        aria-hidden
                        className="size-4 shrink-0 self-start text-muted-foreground transition-colors group-hover:text-(--lb-link)"
                      />
                    </div>
                    {info && (
                      <p
                        title={info}
                        className="line-clamp-2 text-sm leading-6 wrap-anywhere text-muted-foreground"
                      >
                        {info}
                      </p>
                    )}
                    <div className="mt-auto flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 text-sm">
                      {resource === 'bots' && label && (
                        <span className="inline-flex items-center gap-2 text-muted-foreground">
                          <span
                            aria-hidden
                            className={cn(
                              'size-2 rounded-full',
                              item.enabled
                                ? 'bg-emerald-600 dark:bg-emerald-400'
                                : 'bg-muted-foreground/60',
                            )}
                          />
                          {t(label)}
                        </span>
                      )}
                      {linked && (
                        <span
                          className="flex min-w-0 flex-1 items-center gap-1 text-muted-foreground"
                          title={linked.join(', ')}
                        >
                          <span className="truncate">
                            {t('processorWorkbench.linkedBots')} · {linked[0]}
                          </span>
                          {linked.length > 1 && (
                            <span className="shrink-0 text-xs tabular-nums">
                              +{linked.length - 1}
                            </span>
                          )}
                        </span>
                      )}
                      {resource === 'knowledgeBases' && (
                        <span className="truncate text-muted-foreground">
                          {item.engineName}
                        </span>
                      )}
                      {runs &&
                        workspace?.permissions.includes('resource.view') && (
                          <Link
                            className="relative ml-auto inline-flex min-h-8 items-center gap-1.5 rounded-md text-[13px] font-medium text-(--lb-link) hover:underline focus-visible:outline-ring"
                            to={runs}
                          >
                            <Clock3 aria-hidden className="size-3.5" />
                            {t('indexUx.runs')}
                          </Link>
                        )}
                    </div>
                  </li>
                );
              })}
            </ul>
            {matches.length === 0 && (
              <div
                className="grid justify-items-center gap-3 py-12 text-sm text-muted-foreground"
                role="status"
              >
                {t('knowledge.noResults')}
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    setFilter('');
                    setGroup('');
                  }}
                >
                  {t('monitoring.filters.reset')}
                </Button>
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}
