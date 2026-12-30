import { Sparkles } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useLocation } from 'react-router-dom';
import { useCurrentWorkspace, userInfo } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import { useAssistantReady } from './assistant-availability';
import { askAssistant } from './assistant-bridge';
import { currentPage } from './page-context';

type Action =
  'plan' | 'configure' | 'diagnose' | 'replies' | 'build' | 'review';

interface Props {
  task: Action;
  /** For a review, use the bot's routing-specific label and draft. */
  routing?: boolean;
  /** Safe execution identifier or aggregate counts only. No raw input or errors. */
  reference?: string;
  beforeOpen?: () => void;
  className?: string;
  primary?: boolean;
}

/** Draft a request in the existing side panel. Sending and approval stay there. */
export function AssistantAction({
  task,
  routing,
  reference,
  beforeOpen,
  className,
  primary,
}: Props) {
  const { t } = useTranslation();
  const { pathname, search } = useLocation();
  const ready = useAssistantReady();
  const permissions = useCurrentWorkspace()?.permissions;
  if (
    !ready ||
    !userInfo?.account_uuid ||
    !permissions?.includes('runtime.operate')
  )
    return null;
  if (
    task !== 'diagnose' &&
    task !== 'review' &&
    !permissions.includes('resource.manage')
  )
    return null;
  function draft() {
    const page = currentPage(pathname, search)?.page;
    const key =
      task === 'plan' && page === 'knowledge_base'
        ? 'knowledge'
        : task === 'plan' && page === 'add_extension'
          ? 'extension'
          : task;
    const request = t(
      routing
        ? 'botBindings.reviewRequest'
        : 'assistantTasks.' + key + 'Request',
    );
    const confirm =
      task === 'review' || task === 'diagnose'
        ? ''
        : t('assistantTasks.confirm');
    beforeOpen?.();
    askAssistant([request, reference, confirm].filter(Boolean).join('\n'));
  }
  return (
    <Button
      type="button"
      variant={primary ? 'default' : 'ghost'}
      size={primary ? 'default' : 'sm'}
      className={cn(
        'h-auto min-h-8 max-w-full whitespace-normal',
        primary ? 'min-h-10' : 'text-(--lb-link)',
        className,
      )}
      data-testid={'assistant-' + task}
      onClick={draft}
    >
      <Sparkles aria-hidden />
      {t(routing ? 'botBindings.review' : 'assistantTasks.' + task)}
    </Button>
  );
}
