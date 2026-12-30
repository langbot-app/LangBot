import { useCallback, useEffect, useState } from 'react';
import { Box, LoaderCircle, RefreshCw, RotateCcw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { AssistantSandboxState } from '@/app/infra/entities/api';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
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
import { Button } from '@/components/ui/button';
import { Label } from '@/components/ui/label';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Progress } from '@/components/ui/progress';
import { Switch } from '@/components/ui/switch';
import { cn } from '@/lib/utils';

const megabytes = (bytes: number) =>
  bytes < 1024 * 1024 * 1024
    ? `${Math.max(0.1, bytes / 1024 / 1024).toFixed(1)} MB`
    : `${(bytes / 1024 / 1024 / 1024).toFixed(1)} GB`;

/** What the assistant can run things in, and why not when it cannot. */
export default function AssistantSandbox() {
  const { t } = useTranslation();
  const permissions = useCurrentWorkspace()?.permissions ?? [];
  const canManage = permissions.includes('workspace.update');
  const [open, setOpen] = useState(false);
  const [sandbox, setSandbox] = useState<AssistantSandboxState | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const apply = useCallback(
    async (request: () => Promise<AssistantSandboxState>) => {
      setBusy(true);
      try {
        setSandbox(await request());
        setFailed(false);
        return true;
      } catch {
        return false;
      } finally {
        setBusy(false);
      }
    },
    [],
  );
  const load = useCallback(async () => {
    if (!(await apply(() => backendClient.getAssistantSandbox())))
      setFailed(true);
  }, [apply]);
  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const change = async (request: () => Promise<AssistantSandboxState>) => {
    if (!(await apply(request))) toast.error(t('assistant.sandbox.failed'));
  };
  const usable = sandbox?.state === 'ready';
  const persistent = sandbox?.persistent_files === true;
  // Persistent Cloud files can be reset like self-hosted ones.
  const ephemeral = sandbox?.ephemeral === true && !persistent;
  const networkHint = !sandbox?.network
    ? null
    : sandbox.effective_network === false
      ? 'assistant.sandbox.networkUnavailable'
      : sandbox.effective_network &&
          ephemeral &&
          sandbox.backend === 'opensandbox'
        ? 'assistant.sandbox.networkIsolated'
        : null;
  const status = !sandbox
    ? null
    : usable
      ? ephemeral
        ? 'ephemeral'
        : persistent
          ? sandbox.exists
            ? 'awake'
            : 'empty'
          : sandbox.running
            ? 'running'
            : sandbox.awake
              ? 'awake'
              : sandbox.exists
                ? 'asleep'
                : 'empty'
      : sandbox.state;
  const size = sandbox?.size_bytes;
  // Older Box Runtimes do not report retention; they cleared after ~5 idle minutes.
  const retentionMinutes = Math.max(
    1,
    Math.round((sandbox?.retention_sec ?? 300) / 60),
  );
  const duration =
    retentionMinutes % 60 === 0
      ? t('assistant.sandbox.durationHours', { count: retentionMinutes / 60 })
      : t('assistant.sandbox.durationMinutes', { count: retentionMinutes });
  const workspaceLimit = sandbox?.workspace_disk_limit_bytes;

  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            variant="ghost"
            size="icon"
            className="size-7 shrink-0"
            aria-label={t('assistant.sandbox.title')}
            title={t('assistant.sandbox.title')}
          >
            <Box />
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="end"
          collisionPadding={8}
          aria-label={t('assistant.sandbox.title')}
          className="w-[min(20rem,calc(100vw-1rem))] space-y-3 text-sm"
        >
          <div className="flex items-center gap-2">
            <span className="font-medium">{t('assistant.sandbox.title')}</span>
            {status && (
              <span
                className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground"
                role="status"
              >
                <span
                  className={cn(
                    'size-2 rounded-full',
                    usable
                      ? sandbox?.awake || (persistent && sandbox?.exists)
                        ? 'bg-emerald-500'
                        : 'bg-muted-foreground/40'
                      : 'bg-amber-500',
                  )}
                />
                {t(`assistant.sandbox.states.${status}`, {
                  defaultValue: t('assistant.sandbox.states.unreachable'),
                })}
              </span>
            )}
            <Button
              variant="ghost"
              size="icon"
              className={cn('size-7', !status && 'ml-auto')}
              aria-label={t('assistant.sandbox.check')}
              title={t('assistant.sandbox.check')}
              disabled={busy}
              onClick={() => void load()}
            >
              {busy ? <LoaderCircle className="animate-spin" /> : <RefreshCw />}
            </Button>
          </div>
          {failed ? (
            <p className="text-xs text-destructive" role="alert">
              {t('assistant.sandbox.failed')}
            </p>
          ) : (
            sandbox && (
              <p className="text-xs leading-relaxed text-muted-foreground">
                {t(
                  usable
                    ? ephemeral
                      ? 'assistant.sandbox.aboutEphemeral'
                      : persistent
                        ? 'assistant.sandbox.aboutPersistent'
                        : 'assistant.sandbox.about'
                    : `assistant.sandbox.reasons.${sandbox.state}`,
                  {
                    defaultValue: t('assistant.sandbox.reasons.unreachable'),
                    minutes: retentionMinutes,
                    duration,
                  },
                )}
              </p>
            )
          )}
          {sandbox && (usable || sandbox.state === 'off') && (
            <>
              {size !== undefined && sandbox.quota_bytes ? (
                <div className="space-y-1">
                  <Progress
                    value={Math.min(100, (size / sandbox.quota_bytes) * 100)}
                    className="h-1.5"
                    aria-label={t('assistant.sandbox.usage')}
                  />
                  <p className="text-xs text-muted-foreground">
                    {megabytes(size)} / {megabytes(sandbox.quota_bytes)}
                    {sandbox.backend && ` · ${sandbox.backend}`}
                  </p>
                </div>
              ) : (
                sandbox.backend && (
                  <p className="text-xs text-muted-foreground">
                    {sandbox.backend}
                  </p>
                )
              )}
              {persistent && workspaceLimit ? (
                <p className="text-xs text-muted-foreground">
                  {t('assistant.sandbox.workspaceDisk', {
                    used: megabytes(sandbox.workspace_disk_reserved_bytes ?? 0),
                    limit: megabytes(workspaceLimit),
                  })}
                </p>
              ) : null}
              {(['enabled', 'network'] as const).map((key) => (
                <div key={key} className="flex items-center gap-3">
                  <Label
                    htmlFor={`assistant-sandbox-${key}`}
                    className="flex-1 text-xs font-normal"
                  >
                    {t(`assistant.sandbox.${key}`)}
                  </Label>
                  <Switch
                    id={`assistant-sandbox-${key}`}
                    checked={sandbox[key]}
                    disabled={!canManage || busy}
                    onCheckedChange={(value) =>
                      void change(() =>
                        backendClient.updateAssistantSandbox({ [key]: value }),
                      )
                    }
                  />
                </div>
              ))}
              {networkHint && (
                <p className="text-xs text-muted-foreground">
                  {t(networkHint)}
                </p>
              )}
              {canManage && sandbox.exists && !ephemeral && (
                <Button
                  variant="outline"
                  size="sm"
                  className="w-full"
                  disabled={busy}
                  onClick={() => setConfirming(true)}
                >
                  <RotateCcw />
                  {t('assistant.sandbox.reset')}
                </Button>
              )}
            </>
          )}
        </PopoverContent>
      </Popover>
      <AlertDialog open={confirming} onOpenChange={setConfirming}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('assistant.sandbox.reset')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('assistant.sandbox.resetConfirm')}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() =>
                void change(() => backendClient.resetAssistantSandbox())
              }
            >
              {t('assistant.sandbox.reset')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
