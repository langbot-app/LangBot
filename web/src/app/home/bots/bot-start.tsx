import { useEffect, useState } from 'react';
import { ArrowRight, MessageCircle, Sparkles, X } from 'lucide-react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { httpClient, userInfo, useCurrentWorkspace } from '@/app/infra/http';
import type { OnboardingScenario } from '@/app/infra/entities/onboarding';
import { ScenarioArt } from '@/app/wizard/components/scenario-art';
import { TestChatDialog } from '@/app/wizard/components/wizard-test-chat';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { Button } from '@/components/ui/button';
import { askAssistant } from '../components/assistant/assistant-bridge';
import type { SidebarEntityItem } from '../components/home-sidebar/SidebarDataContext';
import { WorkspaceQuotaTooltip } from '../components/workspace-quota/WorkspaceQuotaTooltip';
import { useWorkspaceQuotaStatus } from '../components/workspace-quota/useWorkspaceQuotaStatus';
import { useBoundChat } from './use-bound-chat';

function useCanAsk() {
  return (
    useCurrentWorkspace()?.permissions.includes('runtime.operate') &&
    !!userInfo?.account_uuid
  );
}

export function StartBot({
  resume,
  entry = false,
}: {
  resume: boolean;
  entry?: boolean;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const canAsk = useCanAsk();
  const { bots: quota } = useWorkspaceQuotaStatus();
  const [scenarios, setScenarios] = useState<OnboardingScenario[] | null>(null);

  useEffect(() => {
    if (resume) return;
    let active = true;
    httpClient
      .getOnboardingScenarios()
      .then(({ scenarios }) => {
        if (active) setScenarios(scenarios.slice(0, 4));
      })
      .catch(() => {
        if (active) setScenarios([]);
      });
    return () => {
      active = false;
    };
  }, [resume]);

  const manual = !quota.disabled && (
    <Link
      to="/home/bots?id=new&manual=1"
      className="inline-flex min-h-10 items-center gap-1.5 text-sm font-medium text-(--lb-link) hover:underline"
    >
      {t('workspaceUx.manual')} <ArrowRight className="size-4" />
    </Link>
  );
  const chooseScenario = (
    <WorkspaceQuotaTooltip quota={quota} resource={t('bots.title')}>
      <Button
        disabled={quota.disabled}
        className="min-h-10"
        variant={entry && scenarios?.length ? 'ghost' : 'default'}
        onClick={() => navigate('/wizard')}
      >
        {entry
          ? t(scenarios?.length ? 'botUx.moreScenarios' : 'botUx.scenario')
          : t('bots.createBot')}{' '}
        <ArrowRight />
      </Button>
    </WorkspaceQuotaTooltip>
  );

  return (
    <div data-testid="start-bot">
      <div className="flex flex-wrap items-center justify-between gap-5">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight sm:text-[28px]">
            {t(resume ? 'workspaceUx.resume' : 'wizard.scenario.title')}
          </h1>
          <p className="mt-2 text-sm leading-6 text-muted-foreground">
            {t(resume ? 'workspaceUx.saved' : 'botUx.scenarioBody')}
          </p>
        </div>
        {resume ? (
          <Button asChild>
            <Link to="/wizard">
              {t('workspaceUx.resume')} <ArrowRight />
            </Link>
          </Button>
        ) : entry ? (
          manual
        ) : (
          chooseScenario
        )}
      </div>
      {!resume && scenarios?.length !== 0 && (
        <div
          className="my-6 grid grid-cols-2 gap-3 @3xl:grid-cols-4 sm:my-8"
          aria-busy={!scenarios}
        >
          {scenarios
            ? scenarios.map((scenario) => (
                <button
                  key={scenario.id}
                  type="button"
                  disabled={quota.disabled}
                  className="group flex min-w-0 cursor-pointer flex-col items-start gap-2 rounded-2xl border bg-card p-3 text-left transition-colors hover:border-(--lb-active-border) focus-visible:outline-2 focus-visible:outline-ring disabled:cursor-not-allowed disabled:opacity-60 sm:p-4"
                  onClick={() =>
                    navigate(
                      '/wizard?scenario=' + encodeURIComponent(scenario.id),
                    )
                  }
                >
                  <ScenarioArt
                    id={scenario.id}
                    className="mb-2 w-full max-w-44"
                  />
                  <span className="flex w-full items-center justify-between gap-1 font-semibold group-hover:text-(--lb-link)">
                    {extractI18nObject(scenario.label)}
                    <ArrowRight className="size-4 shrink-0 text-(--lb-link) opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100" />
                  </span>
                  <span className="hidden text-[13px] leading-relaxed text-muted-foreground @lg:block">
                    {extractI18nObject(scenario.description)}
                  </span>
                </button>
              ))
            : Array.from({ length: 4 }, (_, i) => (
                <div
                  key={i}
                  className="h-52 rounded-2xl bg-muted motion-safe:animate-pulse"
                />
              ))}
        </div>
      )}
      <div className="mt-5 flex flex-wrap items-center gap-x-6 gap-y-3 text-sm">
        {canAsk && (
          <Button
            type="button"
            variant="secondary"
            className="h-auto min-h-10 whitespace-normal text-(--lb-link)"
            onClick={() => askAssistant(t('workspaceUx.planRequest'))}
          >
            <Sparkles />
            {t('workspaceUx.plan')}
          </Button>
        )}
        {entry && !resume ? chooseScenario : manual}
      </div>
    </div>
  );
}

// Inspect just the highlighted bot's single bound Chat, never all processors.
export function NextBotStep({
  bot,
  resume,
}: {
  bot: SidebarEntityItem;
  resume: boolean;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const canAsk = useCanAsk();
  const chat = useBoundChat(!resume && bot.enabled ? bot.chatId : undefined);
  const botPath = '/home/bots?id=' + encodeURIComponent(bot.id);
  const needsRunner = chat?.missingRunner;
  const canTest = canAsk && chat && !needsRunner;
  const scope = useCurrentWorkspace()?.workspace.uuid;
  const dismissKey = `langbot:trial-hint:${scope}:${userInfo?.account_uuid}:${bot.id}:${bot.chatId}`;
  const [dismissed, setDismissed] = useState(() => {
    try {
      return localStorage.getItem(dismissKey) === 'hidden';
    } catch {
      return false;
    }
  });
  // A connection or runner problem takes precedence over dismissing the trial hint.
  const optional = bot.enabled && !resume && !needsRunner;
  if (optional && dismissed) return null;

  function dismiss() {
    setDismissed(true);
    try {
      localStorage.setItem(dismissKey, 'hidden');
    } catch {
      // The hint can still be closed until the user leaves this view.
    }
  }

  function nextStep() {
    if (resume)
      return {
        title: t('workspaceUx.resume'),
        hint: t('workspaceUx.saved'),
        action: '/wizard',
      };
    if (!bot.enabled)
      return {
        title: t('workspaceUx.connect'),
        hint: t('botUx.connect'),
        action: botPath,
      };
    if (chat?.missingRunner)
      return {
        title: t('botUx.chooseRunner'),
        hint: t('botUx.runner', { name: chat.name }),
        action:
          '/home/agents?id=' + encodeURIComponent(chat.uuid) + '&tab=config',
      };
    return {
      title: t('workspaceUx.test'),
      hint: t('botUx.test', {
        platform: bot.platform,
        sessions: t('bots.sessionMonitor.title'),
      }),
      action: botPath + '&tab=sessions',
    };
  }
  const { title, hint, action } = nextStep();

  function diagnose() {
    // The named page chip makes the bot context visible and removable.
    navigate(botPath, { state: { assistantHandoff: true } });
    askAssistant(
      t(bot.enabled ? 'botUx.checkRequest' : 'botUx.setupRequest', {
        platform: bot.platform,
      }),
    );
  }

  return (
    <div
      className="relative mb-6 flex items-center gap-6 rounded-2xl bg-muted p-5 sm:p-7"
      data-testid="bot-next-step"
    >
      <div className="min-w-0 flex-1">
        <h2 className="pr-6 text-lg font-semibold wrap-anywhere">
          {title} · {bot.name}
        </h2>
        <p className="mt-2 text-sm leading-relaxed text-muted-foreground wrap-anywhere">
          {hint}
        </p>
        <div className="mt-5 flex flex-wrap items-center gap-x-4 gap-y-2">
          {canTest && (
            <TestChatDialog
              pipelineUuid={chat.uuid}
              example={t('wizardUx.general')}
              onDiagnose={diagnose}
            >
              <Button>
                <MessageCircle />
                {t('wizardUx.try')}
              </Button>
            </TestChatDialog>
          )}
          <Button
            variant={canTest ? 'link' : 'default'}
            asChild
            className={canTest ? 'px-0' : ''}
          >
            <Link to={action}>
              {resume || !bot.enabled || needsRunner
                ? title
                : t('bots.sessionMonitor.title')}{' '}
              <ArrowRight />
            </Link>
          </Button>
          {canAsk && (
            <Button
              variant="ghost"
              type="button"
              className="h-auto whitespace-normal px-0 text-(--lb-link)"
              onClick={diagnose}
            >
              <Sparkles />
              {t(bot.enabled ? 'botUx.troubleshoot' : 'botUx.help')}
            </Button>
          )}
        </div>
      </div>
      {optional && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="absolute top-2 right-2"
          onClick={dismiss}
          aria-label={t('common.close')}
        >
          <X />
        </Button>
      )}
      <img
        src={needsRunner ? '/brand/models.svg' : '/brand/chat.svg'}
        alt=""
        className="mr-5 hidden size-20 @xl:block"
      />
    </div>
  );
}
