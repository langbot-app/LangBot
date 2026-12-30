import { type ReactNode, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ChevronRight, Plus, Search } from 'lucide-react';
import { useCurrentWorkspace } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import EntityLoadState from '@/components/EntityLoadState';
import { Input } from '@/components/ui/input';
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

const kindLabels = {
  agent: 'agents.kindBadgeAgent',
  pipeline: 'agents.kindBadgePipeline',
  event_processor: 'agents.eventProcessor.configurations',
  command_processor: 'agents.commandProcessor.type',
  workflow: 'workflows.title',
};

export function ResourceIndex({
  resource,
  children,
  empty,
  createRoute,
}: {
  resource: keyof typeof resources;
  children?: ReactNode;
  empty?: ReactNode;
  createRoute?: string;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [filter, setFilter] = useState('');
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
  const matches = items.filter((item) =>
    [item.name, item.description, item.platform].some((value) =>
      value?.toLocaleLowerCase().includes(filter.trim().toLocaleLowerCase()),
    ),
  );
  const add = canManage && (
    <WorkspaceQuotaTooltip quota={quota} resource={t(title)}>
      <Button
        className="h-auto min-h-10 max-w-full whitespace-normal"
        disabled={quota.disabled}
        onClick={() => navigate(createRoute ?? route + '?id=new')}
      >
        <Plus />
        {t(create)}
      </Button>
    </WorkspaceQuotaTooltip>
  );

  function subtitle(item: SidebarEntityItem) {
    if (resource === 'bots') {
      const reply =
        item.chatId &&
        data.pipelines.find(
          (p) => p.kind === 'pipeline' && p.id === item.chatId,
        );
      return [item.platform, reply && reply.name !== item.name && reply.name]
        .filter(Boolean)
        .join(' · ');
    }
    if (item.kind)
      return [t(kindLabels[item.kind]), item.description]
        .filter(Boolean)
        .join(' · ');
    return item.description;
  }

  return (
    <section
      className="@container h-full overflow-y-auto overscroll-contain"
      data-resource-index={resource}
    >
      <div className="mx-auto w-full max-w-5xl px-1 pt-3 pb-10 sm:px-6 sm:pt-7">
        {(!empty || items.length > 0) && (
          <div className="mb-7 flex flex-wrap items-center justify-between gap-3">
            <h1 className="text-[26px] font-semibold tracking-tight sm:text-[30px]">
              {t(title)}
            </h1>
            {items.length > 0 && add}
          </div>
        )}
        {resource === 'pipelines' && items.length > 0 && (
          <p className="-mt-4 mb-5 text-sm leading-6 text-muted-foreground">
            {t('botWorkspace.roleHint')}
          </p>
        )}
        {children}
        {items.length === 0 ? (
          (empty ?? (
            <div className="mx-auto flex max-w-md flex-col items-center gap-4 py-16 text-center">
              <img src={`/brand/${icon}.svg`} width="48" height="48" alt="" />
              <h2 className="text-xl font-semibold">
                {t(`workspaceUx.${resource}`)}
              </h2>
              <p className="mb-2 text-sm leading-relaxed text-muted-foreground">
                {resource === 'pipelines'
                  ? t('botWorkspace.roleHint')
                  : t(
                      `sidebarGuide.steps.${resource === 'knowledgeBases' ? 'knowledge' : resource}.description`,
                    )}
              </p>
              {add}
            </div>
          ))
        ) : (
          <>
            {(items.length > 6 || filter) && (
              <div className="relative mb-3 max-w-sm">
                <Search className="absolute top-2.5 left-3 size-4 text-muted-foreground" />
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
            <ul className="space-y-1">
              {matches.map((item) => (
                <li key={item.id}>
                  <Link
                    className="group flex min-h-[72px] items-center gap-3 rounded-2xl px-2 py-3 transition-colors hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring sm:gap-4 sm:px-4"
                    to={`${item.kind === 'workflow' ? '/home/workflows' : route}?id=${encodeURIComponent(item.id)}`}
                  >
                    {item.iconURL ? (
                      <img
                        className="size-9 shrink-0 object-contain"
                        src={item.iconURL}
                        alt=""
                        onError={(event) => {
                          if (
                            !event.currentTarget.src.endsWith('/brand/bots.svg')
                          )
                            event.currentTarget.src = '/brand/bots.svg';
                        }}
                      />
                    ) : item.emoji ? (
                      <span
                        className="grid size-9 shrink-0 place-items-center text-2xl"
                        aria-hidden
                      >
                        {item.emoji}
                      </span>
                    ) : (
                      <img
                        className="size-9"
                        src={`/brand/${icon}.svg`}
                        alt=""
                      />
                    )}
                    <div className="min-w-0 flex-1">
                      <p className="truncate font-medium">{item.name}</p>
                      <p className="truncate text-sm text-muted-foreground">
                        {subtitle(item)}
                      </p>
                    </div>
                    {resource === 'bots' && (
                      <span className="flex max-w-[40%] items-center gap-2 text-sm text-muted-foreground">
                        <span
                          className={`size-2 shrink-0 rounded-full ${item.enabled ? 'bg-emerald-600' : 'bg-muted-foreground/60'}`}
                        />
                        {t(
                          item.enabled
                            ? 'bots.enableConfirmed'
                            : 'bots.disableConfirmed',
                        )}
                      </span>
                    )}
                    <ChevronRight className="size-4 shrink-0 text-muted-foreground group-hover:text-(--lb-link)" />
                  </Link>
                </li>
              ))}
            </ul>
            {!matches.length && (
              <p className="py-8 text-center text-muted-foreground">
                {t('knowledge.noResults')}
              </p>
            )}
          </>
        )}
      </div>
    </section>
  );
}
