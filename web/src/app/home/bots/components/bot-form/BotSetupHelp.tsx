import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import {
  ArrowRight,
  ArrowUpRight,
  MessageCircle,
  Sparkles,
  TriangleAlert,
} from 'lucide-react';
import { useCurrentWorkspace, userInfo } from '@/app/infra/http';
import { askAssistant } from '@/app/home/components/assistant/assistant-bridge';
import { useBoundChat } from '../../use-bound-chat';
import { TestChatDialog } from '@/app/wizard/components/wizard-test-chat';
import { Button } from '@/components/ui/button';

/** Leave the request in the composer. Never include field values, keys or logs. */
export function BotSetupHelp({
  platform,
  docs,
  enabled,
}: {
  platform: string;
  docs?: string | null;
  enabled?: boolean;
}) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const canAsk =
    workspace?.permissions.includes('runtime.operate') &&
    userInfo?.account_uuid;
  if (!platform || (!docs && !canAsk)) return null;

  return (
    <div className="flex flex-wrap items-center gap-x-4 text-sm font-medium text-[var(--lb-link)]">
      {docs && (
        <a
          href={docs}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex min-h-8 items-center gap-1 hover:underline"
        >
          {t('bots.viewAdapterDocs')}
          <ArrowUpRight className="size-4" aria-hidden />
        </a>
      )}
      {canAsk && (
        <button
          type="button"
          className="inline-flex min-h-8 cursor-pointer items-center gap-1.5 text-left hover:underline"
          onClick={() =>
            askAssistant(
              t(enabled ? 'botUx.checkRequest' : 'botUx.setupRequest', {
                platform,
              }),
            )
          }
        >
          <Sparkles className="size-4 shrink-0" aria-hidden />
          {t(enabled ? 'botUx.troubleshoot' : 'botUx.help')}
        </button>
      )}
    </div>
  );
}

export function ChatRunnerNotice({
  chatId,
  platform,
  enabled,
}: {
  chatId: string;
  platform: string;
  enabled?: boolean;
}) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const chat = useBoundChat(chatId);
  if (!chat) return null;
  if (!chat.missingRunner) {
    if (!enabled || !workspace?.permissions.includes('runtime.operate'))
      return null;
    return (
      <TestChatDialog
        pipelineUuid={chatId}
        example={t('wizardUx.general')}
        onDiagnose={
          userInfo?.account_uuid
            ? () => askAssistant(t('botUx.checkRequest', { platform }))
            : undefined
        }
      >
        <Button
          type="button"
          variant="link"
          title={chat.name}
          className="h-auto whitespace-normal p-0 text-(--lb-link) has-[>svg]:px-0"
        >
          <MessageCircle className="size-4" aria-hidden />
          {t('wizardUx.try')}
        </Button>
      </TestChatDialog>
    );
  }
  return (
    <div
      role="status"
      className="flex basis-full items-start gap-2 rounded-xl bg-amber-50 px-4 py-3 text-sm leading-6 text-amber-900 dark:bg-amber-950/40 dark:text-amber-200"
    >
      <TriangleAlert className="mt-1 size-4 shrink-0" aria-hidden />
      <div className="min-w-0 break-words">
        {t('botUx.runner', { name: chat.name })}{' '}
        <Link
          to={`/home/agents?id=${encodeURIComponent(chatId)}&tab=config`}
          className="inline-flex items-center gap-1 font-medium text-[var(--lb-link)] hover:underline"
        >
          {t('botUx.chooseRunner')}
          <ArrowRight className="size-4" aria-hidden />
        </Link>
      </div>
    </div>
  );
}
