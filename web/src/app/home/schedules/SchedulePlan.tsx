import { Sparkles } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useCurrentWorkspace, userInfo } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import { useAssistantReady } from '../components/assistant/assistant-availability';
import { askAssistant } from '../components/assistant/assistant-bridge';

/** A standalone plan, without copying recipients or message bodies. */
export function SchedulePlan() {
  const { t } = useTranslation();
  const ready = useAssistantReady();
  const grants = useCurrentWorkspace()?.permissions;
  if (
    !ready ||
    !userInfo?.account_uuid ||
    !grants?.includes('resource.manage') ||
    !grants.includes('runtime.operate')
  )
    return null;
  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      className="h-auto min-h-9 max-w-full whitespace-normal text-(--lb-link)"
      data-testid="schedule-plan"
      onClick={() => askAssistant(t('knowledgeTasks.plan'))}
    >
      <Sparkles />
      {t('assistantTasks.plan')}
    </Button>
  );
}
