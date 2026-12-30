import { lazy, Suspense, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Copy, MessageCircle, Sparkles } from 'lucide-react';
import { toast } from 'sonner';

import { useCurrentWorkspace } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import { LoadingSpinner } from '@/components/ui/loading-spinner';

const DebugDialog = lazy(
  () => import('@/app/home/pipelines/components/debug-dialog/DebugDialog'),
);

export function WizardTestChat({
  pipelineUuid,
  scenarioId,
  busy,
  onDiagnose,
}: {
  pipelineUuid: string | null;
  scenarioId: string | null;
  busy: boolean;
  onDiagnose?: () => void;
}) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const example = t(
    scenarioId === 'personal-agent'
      ? 'wizardUx.personal'
      : scenarioId === 'team-assistant'
        ? 'wizardUx.team'
        : scenarioId === 'companion'
          ? 'wizardUx.companion'
          : scenarioId === 'customer-service'
            ? 'wizardUx.customer'
            : 'wizardUx.general',
  );

  async function copy() {
    try {
      await navigator.clipboard.writeText(example);
      toast.success(t('common.copySuccess'));
    } catch {
      toast.error(t('common.copyFailed'));
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2 rounded-xl bg-(--lb-field) py-2 pr-2 pl-4 text-left text-sm leading-relaxed">
        <p className="flex-1 select-text">{example}</p>
        <Button
          variant="ghost"
          size="icon"
          className="text-muted-foreground"
          aria-label={t('common.copy')}
          title={t('common.copy')}
          onClick={copy}
        >
          <Copy />
        </Button>
      </div>
      {pipelineUuid && workspace?.permissions.includes('runtime.operate') && (
        <TestChatDialog
          pipelineUuid={pipelineUuid}
          example={example}
          onDiagnose={onDiagnose}
          busy={busy}
        >
          <Button
            disabled={busy}
            className="h-11 w-full"
            data-testid="wizard-test-chat"
          >
            <MessageCircle />
            {t('wizardUx.try')}
          </Button>
        </TestChatDialog>
      )}
    </div>
  );
}

export function TestChatDialog({
  pipelineUuid,
  example,
  children,
  onDiagnose,
  busy = false,
}: {
  pipelineUuid: string;
  example: string;
  children: ReactNode;
  onDiagnose?: () => void;
  busy?: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [connected, setConnected] = useState(false);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>{children}</DialogTrigger>
      <DialogContent className="flex h-[min(85dvh,680px)] flex-col gap-0 overflow-hidden rounded-2xl bg-card p-0 sm:max-w-xl">
        <DialogHeader className="border-b px-5 py-4 pr-10 text-left">
          <DialogTitle className="flex flex-wrap items-center gap-x-3 gap-y-1">
            {t('wizardUx.try')}
            <span
              role="status"
              className="text-xs font-normal text-muted-foreground"
            >
              {t(
                connected
                  ? 'pipelines.debugDialog.connected'
                  : 'pipelines.debugDialog.disconnected',
              )}
            </span>
          </DialogTitle>
          <DialogDescription>{t('wizardUx.testNotice')}</DialogDescription>
        </DialogHeader>
        <Suspense fallback={<LoadingSpinner text={t('wizard.loading')} />}>
          <DebugDialog
            open={open}
            pipelineId={pipelineUuid}
            trialMessage={example}
            compact
            isEmbedded
            onConnectionStatusChange={setConnected}
          />
        </Suspense>
        {onDiagnose && (
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() => {
              setOpen(false);
              onDiagnose();
            }}
            className="mb-2 h-auto self-center whitespace-normal text-(--lb-link)"
            data-testid="wizard-diagnose"
          >
            <Sparkles />
            {t('wizardUx.diagnose')}
          </Button>
        )}
      </DialogContent>
    </Dialog>
  );
}
