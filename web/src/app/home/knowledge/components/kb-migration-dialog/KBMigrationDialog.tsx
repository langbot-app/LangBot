import { useState } from 'react';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { useTranslation } from 'react-i18next';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useAsyncTask, AsyncTaskStatus } from '@/hooks/useAsyncTask';
import { toast } from 'sonner';
import { Loader2 } from 'lucide-react';
import { knowledgeErrorMessage } from '../../knowledge-error';

interface KBMigrationDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  internalKbCount: number;
  externalKbCount: number;
  onMigrationComplete: () => void;
}

export default function KBMigrationDialog({
  open,
  onOpenChange,
  internalKbCount,
  externalKbCount,
  onMigrationComplete,
}: KBMigrationDialogProps) {
  const { t } = useTranslation();
  const [dismissing, setDismissing] = useState(false);

  const [install, setInstall] = useState(true);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState('');
  const asyncTask = useAsyncTask({
    onSuccess: () => {
      toast.success(t('knowledge.migration.success'));
      onOpenChange(false);
      onMigrationComplete();
    },
  });

  const handleMigration = async (installPlugin: boolean) => {
    if (isRunning || dismissing) return;
    setInstall(installPlugin);
    setStarting(true);
    setStartError('');
    asyncTask.reset();
    try {
      const resp = await httpClient.executeRagMigration(installPlugin);
      asyncTask.startTask(resp.task_id);
    } catch (cause) {
      setStartError(knowledgeErrorMessage(cause) || t('common.error'));
    } finally {
      setStarting(false);
    }
  };

  const handleDismiss = async () => {
    setDismissing(true);
    try {
      await httpClient.dismissRagMigration();
      onOpenChange(false);
    } catch {
      toast.error(t('knowledge.migration.dismissError'));
    } finally {
      setDismissing(false);
    }
  };

  const isRunning = starting || asyncTask.status === AsyncTaskStatus.RUNNING;
  const error = startError || asyncTask.error;
  const isError = !!error || asyncTask.status === AsyncTaskStatus.ERROR;
  const totalCount = internalKbCount + externalKbCount;

  return (
    <Dialog
      open={open}
      onOpenChange={(v) => {
        if (!isRunning && !dismissing) onOpenChange(v);
      }}
    >
      <DialogContent
        hideCloseButton={isRunning || dismissing}
        className="max-h-[90dvh] grid-cols-[minmax(0,1fr)] overflow-y-auto sm:max-w-md"
      >
        <DialogHeader className="text-start">
          <DialogTitle className="pe-5">
            {t('knowledge.migration.title')}
          </DialogTitle>
          <DialogDescription>
            {t('knowledge.migration.description')}
          </DialogDescription>
        </DialogHeader>

        <div className="py-2 space-y-3">
          {!isRunning && !isError && (
            <p className="text-sm text-muted-foreground">
              {t('knowledge.migration.detected', {
                total: totalCount,
                internal: internalKbCount,
                external: externalKbCount,
              })}
            </p>
          )}

          {isRunning && (
            <div className="flex items-center gap-3">
              <Loader2 className="h-5 w-5 animate-spin text-primary" />
              <p className="text-sm">{t('knowledge.migration.running')}</p>
            </div>
          )}

          {isError && (
            <div role="alert" className="space-y-2">
              <p className="text-sm text-destructive">
                {t('knowledge.migration.error')}
              </p>
              {error && (
                <p className="max-h-36 overflow-y-auto rounded bg-muted p-2 text-xs wrap-anywhere text-muted-foreground">
                  {error}
                </p>
              )}
            </div>
          )}
        </div>

        <DialogFooter className="flex flex-col gap-2 sm:flex-col">
          {!isRunning && !isError && (
            <>
              <Button
                disabled={dismissing}
                onClick={() => handleMigration(true)}
                className="h-auto min-h-10 w-full whitespace-normal wrap-anywhere"
              >
                {t('knowledge.migration.startWithInstall')}
              </Button>
              <Button
                variant="outline"
                disabled={dismissing}
                onClick={() => handleMigration(false)}
                className="h-auto min-h-10 w-full whitespace-normal wrap-anywhere"
              >
                {t('knowledge.migration.startDataOnly')}
              </Button>
              <p className="text-xs text-muted-foreground text-center">
                {t('knowledge.migration.dataOnlyHint')}
              </p>
            </>
          )}
          {isError && (
            <Button
              disabled={dismissing}
              onClick={() => handleMigration(install)}
              className="h-auto min-h-10 w-full whitespace-normal wrap-anywhere"
            >
              {t('knowledge.migration.retry')}
            </Button>
          )}
          {!isRunning && (
            <Button
              variant="ghost"
              onClick={handleDismiss}
              disabled={dismissing}
              className="h-auto min-h-10 w-full whitespace-normal wrap-anywhere text-destructive hover:text-destructive"
            >
              {t('knowledge.migration.dismiss')}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
