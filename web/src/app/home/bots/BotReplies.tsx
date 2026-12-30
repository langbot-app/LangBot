import { AssistantAction } from '@/app/home/components/assistant/AssistantAction';
import { useCallback, useEffect, useState } from 'react';
import { ArrowRight, MessageCircle, Users } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { TestChatDialog } from '@/app/wizard/components/wizard-test-chat';
import { Button } from '@/components/ui/button';
import { useSidebarData } from '../components/home-sidebar/SidebarDataContext';
import SensitiveToolsWarning, {
  collectSensitiveTools,
} from '../components/sensitive-tools/SensitiveToolsWarning';
import PipelineFormComponent from '../pipelines/components/pipeline-form/PipelineFormComponent';

/** Edit the saved Chat binding independently of the bot connection draft. */
export default function BotReplies({
  chatId,
  botId,
  active,
  onDirtyChange,
}: {
  chatId: string;
  botId: string;
  active: boolean;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const canManage = workspace?.permissions.includes('resource.manage') ?? false;
  const canTest = workspace?.permissions.includes('runtime.operate');
  const { bots, pipelines, refreshPipelines } = useSidebarData();
  const chat = pipelines.find((item) => item.id === chatId);
  const sharedWith = bots
    .filter((bot) => bot.id !== botId && bot.replyIds?.includes(chatId))
    .map((bot) => bot.name);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [runnerAvailable, setRunnerAvailable] = useState(false);
  const [sensitiveTools, setSensitiveTools] = useState<string[]>([]);
  const reportDirty = useCallback(
    (value: boolean) => {
      setDirty(value);
      onDirtyChange(value);
    },
    [onDirtyChange],
  );

  // The full editor's Tools block is intentionally absent here. Keep its
  // warning visible before users try a reply or connect a shared Chat.
  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    backendClient
      .getPipelineExtensions(chatId)
      .then((data) => {
        if (cancelled) return;
        setSensitiveTools(
          collectSensitiveTools(
            data.available_platform_tools ?? [],
            data.allowed_platform_tools ?? [],
            data.available_workspace_operations ?? [],
            data.workspace_operations ?? [],
          ),
        );
      })
      .catch(() => {
        // Extension metadata is optional. A failed refresh keeps the last warning.
      });
    return () => {
      cancelled = true;
    };
  }, [active, chatId]);

  return (
    <section
      data-testid="bot-replies"
      aria-label={t('botWorkspace.replies')}
      className="mx-auto flex h-full min-h-0 w-full min-w-0 max-w-3xl flex-1 flex-col gap-4 pt-2"
    >
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
          <h2 className="truncate text-base font-semibold" title={chat?.name}>
            {chat?.name || t('botWorkspace.replies')}
          </h2>
          <SensitiveToolsWarning
            tools={sensitiveTools}
            settingsPage={t('pipelines.extensions.title')}
          />
          {dirty ? (
            <span className="text-sm text-muted-foreground" role="status">
              {t('pipelines.unsavedChanges')}
            </span>
          ) : (
            <Link
              data-testid="bot-replies-full"
              to={`/home/agents?id=${encodeURIComponent(chatId)}&tab=config`}
              className="inline-flex min-h-9 items-center gap-1 text-sm font-medium text-(--lb-link) hover:underline"
            >
              {t('botWorkspace.fullEditor')} <ArrowRight className="size-4" />
            </Link>
          )}
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          {active && !dirty && !saving && <AssistantAction task="replies" />}
          {active && canTest && runnerAvailable && !dirty && !saving && (
            <TestChatDialog
              pipelineUuid={chatId}
              example={t('wizardUx.general')}
            >
              <Button
                type="button"
                variant="outline"
                data-testid="bot-replies-test"
              >
                <MessageCircle /> {t('wizardUx.try')}
              </Button>
            </TestChatDialog>
          )}
          {canManage && (
            <Button
              type="submit"
              form="pipeline-form"
              disabled={!active || !dirty || saving}
              aria-busy={saving}
              data-testid="bot-replies-save"
            >
              {t(saving ? 'common.saving' : 'common.save')}
            </Button>
          )}
        </div>
      </div>
      {sharedWith.length > 0 && (
        <div
          data-testid="bot-replies-shared"
          role="status"
          className="flex max-h-24 shrink-0 items-start gap-2 overflow-y-auto rounded-xl bg-amber-50 px-4 py-3 text-sm leading-6 text-amber-900 dark:bg-amber-950/40 dark:text-amber-200"
        >
          <Users className="mt-1 size-4 shrink-0" aria-hidden />
          <p className="min-w-0 wrap-anywhere">
            {t('botWorkspace.shared', {
              names: sharedWith.join(t('sensitiveTools.listSeparator')),
            })}
          </p>
        </div>
      )}
      <div className="min-h-0 flex-1">
        <fieldset
          className="contents"
          disabled={!canManage || !active || saving}
        >
          <PipelineFormComponent
            pipelineId={chatId}
            isEditMode
            replyOnly
            disableForm={!canManage || !active}
            showButtons={false}
            onDirtyChange={reportDirty}
            onSavingChange={setSaving}
            onRunnerAvailableChange={setRunnerAvailable}
            onFinish={refreshPipelines}
          />
        </fieldset>
      </div>
    </section>
  );
}
