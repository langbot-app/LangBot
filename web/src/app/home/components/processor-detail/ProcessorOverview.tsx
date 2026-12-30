import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import {
  ArrowRight,
  Bot,
  ChevronRight,
  Cpu,
  FlaskConical,
  MessageCircle,
  Puzzle,
  SquareTerminal,
  Wrench,
} from 'lucide-react';
import type { AgentKind } from '@/app/infra/entities/api';
import { useCurrentWorkspace } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import { AssistantAction } from '../assistant/AssistantAction';
import { useSidebarData } from '../home-sidebar/SidebarDataContext';

import { incomingLabels } from '../../bots/bound-processors';

type ProcessorKind = Exclude<AgentKind, 'workflow'>;

export interface ProcessorSummary {
  id: string;
  kind: ProcessorKind;
  description?: string;
  runner?: unknown;
  events?: string[];
  commands?: string[];
}

const kinds = {
  pipeline: [
    'agents.pipelineType',
    'processorUx.pipeline',
    'processorWorkbench.testChat',
  ],
  agent: [
    'agents.agentType',
    'processorUx.agent',
    'processorWorkbench.testEvent',
  ],
  event_processor: [
    'agents.fromPlugin',
    'processorUx.plugin',
    'processorWorkbench.testEvent',
  ],
  command_processor: [
    'agents.commandProcessor.type',
    'agents.commandProcessor.notice',
    'processorWorkbench.testCommand',
  ],
} as const;

export type ProcessorFocus = 'settings' | 'tools' | 'debug';

export function ProcessorOverview({
  summary,
  dirty,
  canTest,
  open,
}: {
  summary: ProcessorSummary;
  dirty: boolean;
  canTest: boolean;
  open: (focus: ProcessorFocus) => void;
}) {
  const { t } = useTranslation();
  const { bots, listStatus, refreshBots } = useSidebarData();
  const { id, kind, description, runner, events, commands } = summary;
  const manage = useCurrentWorkspace()?.permissions.includes('resource.manage');
  const [title, hint, trial] = kinds[kind];
  const isChat = kind === 'pipeline';
  const ai = isChat || kind === 'agent';
  const bound = bots.filter((bot) => bot.processorIds?.includes(id));
  const engine = typeof runner === 'string' ? runner : '';
  const label = engine.match(/^plugin:[^/]+\/([^/]+)/)?.[1] ?? engine;
  const saved =
    label || (ai ? t('botUx.chooseRunner') : t('agents.selectProcessorPlugin'));
  const Icon = ai ? Cpu : kind === 'event_processor' ? Puzzle : SquareTerminal;
  const features = isChat
    ? t('pipelines.chatConfig.toolsHint')
    : events?.length
      ? events.includes('*')
        ? t('agents.allEvents')
        : t('agents.configuredEventsCount', { count: events.length })
      : t('agents.eventsAndToolsDescription');
  const canTry = canTest && !!engine;
  const links = [
    {
      icon: Icon,
      title: t(
        ai
          ? 'processorWorkbench.aiSettings'
          : 'agents.eventProcessor.pluginSettings',
      ),
      value: commands?.length ? [saved, ...commands].join(' · ') : saved,
      focus: 'settings' as const,
    },
    ...(ai
      ? [
          {
            icon: Wrench,
            title: t(
              isChat ? 'pipelines.chatConfig.tools' : 'agents.eventsAndTools',
            ),
            value: features,
            focus: 'tools' as const,
          },
        ]
      : []),
  ];

  return (
    <div
      data-testid="processor-overview"
      className="@container/summary mx-auto w-full max-w-3xl space-y-8 px-1 pt-2 pb-8"
    >
      <div className="flex items-start gap-5 rounded-(--lb-radius-card) bg-muted px-5 py-6 @lg/summary:px-7 @lg/summary:py-7">
        <img
          src={
            isChat
              ? '/brand/chat.svg'
              : ai
                ? '/brand/bots.svg'
                : '/brand/extensions.svg'
          }
          alt=""
          className="mt-1 size-14 shrink-0 @max-sm/summary:hidden"
        />
        <div className="min-w-0 space-y-2">
          <h2 className="text-lg font-semibold">{t(title)}</h2>
          <p className="text-sm leading-6 text-muted-foreground wrap-anywhere">
            {description?.trim() || t(hint)}
          </p>
          {dirty && (
            <p className="text-sm text-amber-700 dark:text-amber-300">
              {t('processorWorkbench.saved')}
            </p>
          )}
          <div className="flex flex-wrap items-center gap-2 pt-2">
            <Button
              type="button"
              data-testid="processor-primary-action"
              onClick={() => open(canTry ? 'debug' : 'settings')}
              className="h-auto min-h-10 max-w-full whitespace-normal"
            >
              {canTry ? (
                isChat ? (
                  <MessageCircle />
                ) : (
                  <FlaskConical />
                )
              ) : (
                <Icon />
              )}
              {canTry ? t(trial) : t('pipelines.configuration')}
            </Button>
            {!dirty && <AssistantAction task="configure" />}
          </div>
        </div>
      </div>

      <section className="space-y-2">
        <h2 className="font-semibold">{t('pipelines.configuration')}</h2>
        <div className="space-y-1 rounded-(--lb-radius-card) border border-border/70 bg-card p-1">
          {links.map(({ icon: RowIcon, title: rowTitle, value, focus }) => (
            <button
              type="button"
              key={focus}
              data-testid={'processor-open-' + focus}
              onClick={() => open(focus)}
              className="group flex min-h-20 w-full cursor-pointer items-center gap-3 rounded-(--lb-radius-button) px-3 py-3 text-left transition-colors hover:bg-muted focus-visible:outline-ring @md/summary:px-5"
            >
              <RowIcon
                className="size-5 shrink-0 text-muted-foreground"
                aria-hidden
              />
              <span className="min-w-0 flex-1 space-y-1 wrap-anywhere">
                <span className="block font-medium">{rowTitle}</span>
                <span className="block text-sm leading-5 text-muted-foreground">
                  {value}
                </span>
              </span>
              <ChevronRight
                className="size-4 shrink-0 text-muted-foreground group-hover:text-(--lb-link)"
                aria-hidden
              />
            </button>
          ))}
        </div>
      </section>

      <section className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-semibold">
            {t('processorWorkbench.linkedBots')}
            {listStatus.bots === 'ready' && (
              <span className="ml-2 text-sm font-normal text-muted-foreground">
                {bound.length}
              </span>
            )}
          </h2>
          {manage && (
            <Link
              to="/home/bots"
              className="inline-flex items-center gap-1 text-sm text-(--lb-link) hover:underline"
            >
              {t(
                ai
                  ? 'processorWorkbench.link'
                  : 'agents.commandProcessor.bindBot',
              )}{' '}
              <ArrowRight className="size-4" />
            </Link>
          )}
        </div>
        {listStatus.bots === 'error' ? (
          <Button variant="outline" onClick={() => void refreshBots()}>
            {t('common.retry')}
          </Button>
        ) : listStatus.bots !== 'ready' ? (
          <p role="status" className="text-sm text-muted-foreground">
            {t('common.loading')}
          </p>
        ) : (
          <>
            <p className="text-sm text-muted-foreground">
              {t(
                bound.length
                  ? 'processorWorkbench.botHint'
                  : 'processorWorkbench.unused',
              )}
            </p>
            {bound.length > 0 && (
              <div className="space-y-1 rounded-(--lb-radius-card) border border-border/70 bg-card p-1">
                {bound.map((bot) => {
                  const labels = bot.incoming
                    ? incomingLabels(bot.incoming, id, t)
                    : [];
                  return (
                    <Link
                      key={bot.id}
                      className="group flex min-h-14 items-center gap-3 rounded-(--lb-radius-button) px-3 py-2 text-sm transition-colors hover:bg-muted hover:text-(--lb-link) focus-visible:outline-ring @md/summary:px-5"
                      to={
                        '/home/bots?id=' +
                        encodeURIComponent(bot.id) +
                        (ai
                          ? '&tab=advanced&section=routes'
                          : '&tab=advanced&section=plugins')
                      }
                    >
                      <Bot
                        className="size-4.5 shrink-0 text-muted-foreground"
                        aria-hidden
                      />
                      <span className="min-w-0 flex-1 wrap-anywhere">
                        <span className="font-medium">{bot.name}</span>
                        {labels.length > 0 && (
                          <span className="block mt-0.5 text-xs leading-5 text-muted-foreground">
                            {labels.join(' / ')}
                          </span>
                        )}
                      </span>
                      <span className="text-xs text-muted-foreground">
                        {t(
                          bot.enabled
                            ? 'bots.enableConfirmed'
                            : 'bots.disableConfirmed',
                        )}
                      </span>
                      <ChevronRight
                        className="size-4 shrink-0 text-muted-foreground group-hover:text-(--lb-link)"
                        aria-hidden
                      />
                    </Link>
                  );
                })}
              </div>
            )}
          </>
        )}
      </section>
    </div>
  );
}
