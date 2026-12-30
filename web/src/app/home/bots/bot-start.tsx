import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { useAssistantReady } from '@/app/home/components/assistant/assistant-availability';
import { useState } from 'react';
import { ArrowRight, MessageCircle, Plus, Sparkles, X } from 'lucide-react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { userInfo, useCurrentWorkspace } from '@/app/infra/http';
import { TestChatDialog } from '@/app/wizard/components/wizard-test-chat';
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

export function StartBot({ resume }: { resume: boolean }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { bots: quota } = useWorkspaceQuotaStatus();
  const canBuild = useAssistantReady() && !quota.disabled;
  return (
    <div
      data-testid="start-bot"
      className="mx-auto flex max-w-lg flex-col items-center gap-4 py-14 text-center sm:py-24"
    >
      <img src="/brand/bots.svg" width="64" height="64" alt="" />
      <h1 className="text-2xl font-semibold tracking-tight sm:text-[28px]">
        {t('botWorkspace.first')}
      </h1>
      <p className="max-w-sm text-sm leading-6 text-muted-foreground">
        {t('botWorkspace.intro')}
      </p>
      <div className="mt-2 flex flex-wrap items-center justify-center gap-2">
        {canBuild && <AssistantAction task="build" primary />}
        <WorkspaceQuotaTooltip quota={quota} resource={t('bots.title')}>
          <Button
            variant={canBuild ? 'outline' : 'default'}
            className="min-h-10"
            disabled={quota.disabled}
            onClick={() => navigate('/home/bots?id=new')}
          >
            <Plus /> {t('bots.createBot')}
          </Button>
        </WorkspaceQuotaTooltip>
      </div>
      {resume && (
        <Link
          className="mt-2 inline-flex items-center gap-1 text-sm text-muted-foreground hover:underline"
          to="/wizard"
        >
          {t('botWorkspace.saved')} <ArrowRight className="size-4" />
        </Link>
      )}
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
        action: botPath + '&tab=config',
      };
    if (chat?.missingRunner)
      return {
        title: t('botUx.chooseRunner'),
        hint: t('botUx.runner', { name: chat.name }),
        action: botPath + '&tab=replies',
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
