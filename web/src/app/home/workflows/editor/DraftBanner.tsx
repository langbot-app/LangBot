import { CircleCheck, LoaderCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';

/** Says that the canvas shows a draft of the assistant, not the workflow. */
export default function DraftBanner({
  steps,
  done,
  dirty,
  onClose,
}: {
  steps: number;
  done: boolean;
  dirty: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Card
      role="status"
      data-testid="workflow-draft"
      className="absolute top-14 right-3 z-20 max-w-[calc(100%-1.5rem)] flex-row @max-3xl/editor:top-28 @max-3xl/editor:left-3 items-center gap-2 rounded-lg px-3 py-1.5 text-xs shadow-sm"
    >
      {done ? (
        <CircleCheck className="size-4 shrink-0 text-primary" />
      ) : (
        <LoaderCircle className="size-4 shrink-0 animate-spin text-primary motion-reduce:animate-none" />
      )}
      <span className="min-w-0">
        <span className="font-medium">
          {t(
            done
              ? 'workflows.ai.draftDone'
              : steps
                ? 'workflows.ai.drafting'
                : 'workflows.ai.preparing',
            { count: steps },
          )}
        </span>{' '}
        <span className="text-muted-foreground @max-3xl/editor:hidden">
          {t(dirty ? 'workflows.ai.draftDirty' : 'workflows.ai.draftHint')}
        </span>
      </span>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-7 shrink-0 px-2 text-xs"
        onClick={onClose}
      >
        {t('workflows.ai.draftClose')}
      </Button>
    </Card>
  );
}
