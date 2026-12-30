import { needsBindingSummary } from './bound-processors';
import BotBindingSummary from './BotBindingSummary';
import { cn } from '@/lib/utils';
import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { useAssistantReady } from '@/app/home/components/assistant/assistant-availability';
import { type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { uiLocale } from '@/i18n/locale';
import { Skeleton } from '@/components/ui/skeleton';
import { useExecutions } from '../monitoring/hooks/useExecutions';
import {
  ArrowUpRight,
  ArrowRight,
  ChevronRight,
  MessageCircle,
  SlidersHorizontal,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { Bot } from '@/app/infra/entities/api';
import { useCurrentWorkspace, userInfo } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import { TestChatDialog } from '@/app/wizard/components/wizard-test-chat';
import { useSidebarData } from '../components/home-sidebar/SidebarDataContext';
import { askAssistant } from '../components/assistant/assistant-bridge';
import { useBoundChat } from './use-bound-chat';
import { singleChatId } from './chat-readiness';
import AdapterIcon from './components/bot-form/AdapterIcon';
import { BotSetupHelp } from './components/bot-form/BotSetupHelp';

function RecentRuns({
  botId,
  fallback,
  renderActions,
}: {
  botId: string;
  renderActions: (diagnose: ReactNode) => ReactNode;
  fallback: ReactNode;
}) {
  const { t } = useTranslation();
  const { result, loading, windowUsed } = useExecutions({
    selectedBots: [botId],
    selectedPipelines: [],
    selectedAgents: [],
    source: 'all',
    mode: 'real',
    statusGroup: 'all',
    timeRange: 'last24Hours',
    customDateRange: null,
    limit: 1,
    offset: 0,
  });
  const stats = result?.summary?.executions;
  const ready = useAssistantReady();
  if (loading) return <Skeleton className="h-14 w-48 max-w-full bg-border" />;
  if (!stats?.total) return fallback;
  const link =
    '/home/monitoring?view=records&botId=' +
    encodeURIComponent(botId) +
    '&from=bot';
  return (
    <div
      data-testid="bot-recent-runs"
      className="flex flex-wrap items-center justify-between gap-4"
    >
      <div className="space-y-2">
        <h2 className="text-sm font-medium text-muted-foreground">
          {t('monitoring.filters.last24Hours')} ·{' '}
          {t('monitoring.execution.filters.modeLive')}
        </h2>
        <div className="flex flex-wrap items-center gap-x-5 gap-y-1 @md:gap-x-8">
          <Link
            to={link}
            className="group inline-flex items-baseline gap-2 rounded text-sm hover:text-(--lb-link) focus-visible:outline-ring"
          >
            {t('monitoring.execution.cards.totalExecutions')}
            <b className="text-2xl font-semibold tabular-nums">
              {stats.total.toLocaleString(uiLocale())}
            </b>
            <ArrowUpRight
              aria-hidden
              className="size-3.5 self-center text-muted-foreground group-hover:text-(--lb-link)"
            />
          </Link>
          <Link
            to={link + '&status=failed'}
            className="group inline-flex items-baseline gap-2 rounded text-sm hover:text-(--lb-link) focus-visible:outline-ring"
          >
            {t('monitoring.execution.cards.failed')}
            <b
              className={
                'text-2xl font-semibold tabular-nums ' +
                (stats.failed ? 'text-red-700 dark:text-red-400' : '')
              }
            >
              {stats.failed.toLocaleString(uiLocale())}
            </b>
            <ArrowUpRight
              aria-hidden
              className="size-3.5 self-center text-muted-foreground group-hover:text-(--lb-link)"
            />
          </Link>
        </div>
      </div>
      {renderActions(
        stats.failed && windowUsed && ready ? (
          <AssistantAction
            task="diagnose"
            primary
            reference={
              windowUsed.startTime +
              ' – ' +
              windowUsed.endTime +
              ' · ' +
              t('monitoring.execution.filters.modeLive') +
              ' · ' +
              t('monitoring.execution.cards.failed') +
              ' ' +
              stats.failed
            }
          />
        ) : null,
      )}
    </div>
  );
}

function SettingRow({
  id,
  icon,
  label,
  hint,
  onOpen,
  disabled,
}: {
  id: string;
  icon: ReactNode;
  label: string;
  hint: string;
  onOpen: () => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onOpen}
      disabled={disabled}
      data-testid={id}
      className="group flex min-h-20 w-full cursor-pointer items-center gap-4 rounded-(--lb-radius-button) px-2 py-3 text-left transition-colors hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring disabled:cursor-default disabled:opacity-60 @md:px-3"
    >
      <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-muted group-hover:bg-background">
        {icon}
      </span>
      <span className="min-w-0 flex-1 space-y-1 wrap-anywhere">
        <span className="block font-medium">{label}</span>
        <span className="block text-sm leading-5 text-muted-foreground">
          {hint}
        </span>
      </span>
      <ChevronRight
        aria-hidden
        className="size-4 shrink-0 text-muted-foreground group-hover:text-(--lb-link)"
      />
    </button>
  );
}

/** Show saved information only. Load the editors when the user opens a setting. */
export default function BotOverview({
  bot,
  platform,
  supportedEvents,
  open,
  dirty,
  replyDirty,
  routeChanged,
}: {
  bot: Bot;
  platform: string;
  supportedEvents?: string[];
  open: (tab: string, section?: 'routes' | 'plugins', ruleId?: string) => void;
  dirty?: 'advanced' | 'config';
  replyDirty: boolean;
  routeChanged: boolean;
}) {
  const { t } = useTranslation();
  const ready = useAssistantReady();
  const permissions = useCurrentWorkspace()?.permissions || [];
  const canManage = permissions.includes('resource.manage');
  const { pipelines } = useSidebarData();
  const id = singleChatId(bot.event_bindings);
  const showBindings = needsBindingSummary(bot, canManage ? id : undefined);
  const chat = useBoundChat(canManage ? id : undefined);
  const name = chat?.name || pipelines.find((p) => p.id === id)?.name;
  const canTest =
    chat &&
    !chat.missingRunner &&
    !replyDirty &&
    !routeChanged &&
    permissions.includes('runtime.operate');
  const pending = t('pipelines.unsavedChanges');
  const needsEngine = canManage && chat?.missingRunner && !routeChanged;
  const delegate =
    ready && canManage && !!id && !dirty && !replyDirty && !routeChanged;
  const next = replyDirty
    ? 'replies'
    : dirty
      ? dirty
      : needsEngine
        ? 'replies'
        : !bot.enable && canManage
          ? 'config'
          : 'sessions';
  const nextLabel =
    next === 'config'
      ? t('botWorkspace.platform')
      : next === 'replies'
        ? t('botWorkspace.configure')
        : next === 'advanced'
          ? t('botWorkspace.advanced')
          : t('bots.sessionMonitor.title');
  const hint =
    dirty || replyDirty
      ? pending
      : needsEngine
        ? t('botUx.runner', { name: chat.name })
        : !bot.enable
          ? t('botUx.connect')
          : t('botUx.test', {
              platform,
              sessions: t('bots.sessionMonitor.title'),
            });
  const offerSetup = delegate && !canTest && next === 'replies';
  function renderActions(active: boolean, diagnose?: ReactNode) {
    const trialFirst = !active && canTest && next === 'sessions';
    return (
      <div className="flex flex-wrap items-center gap-2">
        {diagnose}
        {offerSetup && <AssistantAction task="replies" primary />}
        {(next !== 'sessions' || permissions.includes('resource.view')) && (
          <Button
            type="button"
            onClick={() => open(next)}
            variant={
              diagnose || offerSetup || trialFirst ? 'outline' : 'default'
            }
          >
            {nextLabel}
            <ArrowRight />
          </Button>
        )}
        {canTest && id && (
          <TestChatDialog
            pipelineUuid={id}
            example={t('wizardUx.general')}
            onDiagnose={
              userInfo?.account_uuid
                ? () => askAssistant(t('botUx.checkRequest', { platform }))
                : undefined
            }
          >
            <Button type="button" variant={trialFirst ? 'default' : 'outline'}>
              <MessageCircle />
              {t('wizardUx.try')}
            </Button>
          </TestChatDialog>
        )}
      </div>
    );
  }
  const message = (
    <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
      <div className="min-w-0 flex-1 basis-64 space-y-1">
        <h2 className="text-lg font-semibold wrap-anywhere">
          {dirty || replyDirty
            ? pending
            : needsEngine
              ? t('botUx.chooseRunner')
              : bot.enable
                ? t('botWorkspace.checkDelivery')
                : t('botWorkspace.offline')}
        </h2>
        {!dirty && !replyDirty && (
          <p className="text-sm leading-6 text-muted-foreground wrap-anywhere">
            {hint}
          </p>
        )}
      </div>
      {renderActions(false)}
    </div>
  );
  return (
    <section
      className={cn(
        '@container mx-auto w-full pb-6 pt-2',
        showBindings ? 'space-y-4' : 'space-y-6',
      )}
      data-testid="bot-overview"
    >
      <div className="flex flex-wrap items-center gap-4 rounded-(--lb-radius-card) bg-muted px-4 py-4 @lg:gap-5 @lg:px-6">
        <img
          src="/brand/bots.svg"
          className="size-12 shrink-0 @max-sm:hidden"
          alt=""
        />
        <div className="min-w-0 flex-1 space-y-2">
          {next === 'sessions' &&
          bot.enable &&
          bot.uuid &&
          permissions.includes('resource.view') ? (
            <RecentRuns
              botId={bot.uuid}
              fallback={message}
              renderActions={(diagnose) => renderActions(true, diagnose)}
            />
          ) : (
            message
          )}
        </div>
      </div>
      {showBindings && (
        <BotBindingSummary
          bot={bot}
          supportedEvents={supportedEvents}
          canManage={canManage}
          dirty={!!dirty || replyDirty}
          open={open}
        />
      )}
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-semibold">{t('bots.configuration')}</h2>
          {canManage &&
            !dirty &&
            !replyDirty &&
            (delegate && !offerSetup ? (
              <AssistantAction task="replies" />
            ) : (
              <BotSetupHelp platform={platform} enabled={bot.enable} />
            ))}
        </div>
        <div
          className={cn(
            'grid gap-1 rounded-(--lb-radius-card) border bg-card p-1',
            showBindings &&
              (id && canManage ? '@3xl:grid-cols-3' : '@xl:grid-cols-2'),
          )}
        >
          <SettingRow
            id="open-platform"
            icon={
              <AdapterIcon
                name={bot.adapter}
                className="size-6 rounded-md object-contain"
              />
            }
            label={t('botWorkspace.platform')}
            hint={platform}
            onOpen={() => open('config')}
          />
          {id && canManage && (
            <SettingRow
              id="bot-reply-overview"
              icon={<img src="/brand/chat.svg" className="size-7" alt="" />}
              label={t('botWorkspace.replies')}
              hint={replyDirty ? pending : name || t('botWorkspace.replyHint')}
              onOpen={() => open('replies')}
              disabled={routeChanged && !replyDirty}
            />
          )}
          <SettingRow
            id="open-advanced"
            icon={
              <SlidersHorizontal className="size-5 text-muted-foreground" />
            }
            label={t('botWorkspace.advanced')}
            hint={t('botWorkspace.advancedHint')}
            onOpen={() => open('advanced')}
          />
        </div>
      </div>
    </section>
  );
}
