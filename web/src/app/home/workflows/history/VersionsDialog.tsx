import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { RotateCcw } from 'lucide-react';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { backendClient } from '@/app/infra/http';
import type { WorkflowVersion } from '@/app/infra/entities/api';

/** Saved versions of a workflow; restoring one keeps the replaced state as a version too. */
export default function VersionsDialog({
  workflowId,
  revision,
  open,
  onOpenChange,
  dirty,
  canRestore,
  onRestored,
}: {
  workflowId: string;
  revision?: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Unsaved edits would be replaced by the restored version. */
  dirty: boolean;
  canRestore: boolean;
  onRestored: () => void;
}) {
  const { t, i18n } = useTranslation();
  const [versions, setVersions] = useState<WorkflowVersion[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [restoring, setRestoring] = useState<WorkflowVersion | null>(null);

  useEffect(() => {
    if (!open) return;
    let active = true;
    setVersions(null);
    setFailed(false);
    backendClient
      .getWorkflowVersions(workflowId)
      .then((result) => {
        if (active) setVersions(result.versions);
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [open, workflowId, attempt]);

  const when = (value: string | null) =>
    value
      ? new Date(value).toLocaleString(i18n.language, {
          dateStyle: 'medium',
          timeStyle: 'short',
        })
      : '';

  const restore = async () => {
    if (!restoring) return;
    try {
      await backendClient.restoreWorkflowVersion(
        workflowId,
        restoring.version,
        revision,
      );
      toast.success(
        t('workflows.versions.restored', { version: restoring.version }),
      );
      onOpenChange(false);
      onRestored();
    } catch (error) {
      if ((error as { code?: string })?.code === 'config_conflict') {
        toast.error(t('common.settingsChanged'));
        return;
      }
      toast.error(
        (error as { msg?: string })?.msg || t('common.operationFailed'),
      );
    }
  };

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="flex max-h-[90dvh] flex-col p-4 sm:max-w-lg sm:p-6">
          <DialogHeader className="text-left">
            <DialogTitle>{t('workflows.versions.title')}</DialogTitle>
            <DialogDescription>
              {t('workflows.versions.description')}
            </DialogDescription>
          </DialogHeader>
          <div className="min-h-0 overflow-y-auto overscroll-contain">
            {failed ? (
              <div
                role="alert"
                className="flex items-center justify-between gap-2 px-2 py-5 text-sm text-muted-foreground"
              >
                {t('common.loadFailedTitle')}
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setAttempt((n) => n + 1)}
                >
                  {t('common.retry')}
                </Button>
              </div>
            ) : (
              !versions && (
                <p
                  role="status"
                  className="py-6 text-center text-sm text-muted-foreground"
                >
                  {t('common.loading')}
                </p>
              )
            )}
            {versions && !versions.length && (
              <p className="py-6 text-center text-sm text-muted-foreground">
                {t('workflows.versions.empty')}
              </p>
            )}
            <ol className="space-y-2">
              {versions?.map((version, index) => {
                const restoredFrom = version.note?.startsWith('restore:')
                  ? version.note.slice(8)
                  : null;
                return (
                  <li
                    key={version.version}
                    className="flex items-start gap-2.5 rounded-(--lb-radius-button) px-2 py-3 first:bg-muted/70 sm:items-center sm:gap-3 sm:px-3"
                  >
                    <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-card text-sm font-medium tabular-nums text-muted-foreground">
                      v{version.version}
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="break-words text-sm font-medium [overflow-wrap:anywhere]">
                          {version.name}
                        </span>
                        {index === 0 && (
                          <Badge variant="secondary">
                            {t('workflows.versions.current')}
                          </Badge>
                        )}
                      </div>
                      <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
                        {when(version.created_at)}
                        {' · '}
                        {t('workflows.versions.steps', {
                          count: version.step_count,
                        })}
                        {restoredFrom &&
                          ` · ${t('workflows.versions.restoredFrom', { version: restoredFrom })}`}
                      </p>
                      {!restoredFrom && version.note && (
                        <p className="mt-1 text-xs leading-relaxed text-muted-foreground [overflow-wrap:anywhere]">
                          {version.note}
                        </p>
                      )}
                    </div>
                    {canRestore && index > 0 && (
                      <Button
                        size="sm"
                        variant="outline"
                        className="shrink-0 max-sm:gap-1 max-sm:px-2"
                        onClick={() => setRestoring(version)}
                      >
                        <RotateCcw />
                        {t('workflows.versions.restore')}
                      </Button>
                    )}
                  </li>
                );
              })}
            </ol>
          </div>
        </DialogContent>
      </Dialog>
      <AlertDialog
        open={!!restoring}
        onOpenChange={(value) => !value && setRestoring(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t('workflows.versions.confirmTitle', {
                version: restoring?.version,
              })}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                dirty
                  ? 'workflows.versions.confirmDirty'
                  : 'workflows.versions.confirm',
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter className="max-sm:gap-2">
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction onClick={() => void restore()}>
              {t('workflows.versions.restore')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
