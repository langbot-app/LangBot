import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Loader2 } from 'lucide-react';
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog';
import { Button } from '@/components/ui/button';
import { showBotError } from '@/app/home/bots/bot-error';
import { httpClient } from '@/app/infra/http/HttpClient';

interface LineAdapterUpgradeProps {
  botId: string;
  updatedAt?: string;
  getSavedLineRevision: () => string | undefined;
  formDirty: boolean;
  disabled: boolean;
  refreshRequired: boolean;
  onRefreshAfterRollback: () => Promise<boolean>;
  onUpgraded: (adapter: 'line-omni', enabled: boolean) => void;
}

export default function LineAdapterUpgrade({
  botId,
  updatedAt,
  getSavedLineRevision,
  formDirty,
  disabled,
  refreshRequired,
  onRefreshAfterRollback,
  onUpgraded,
}: LineAdapterUpgradeProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  async function refreshAfterRollback() {
    if (await onRefreshAfterRollback()) {
      setOpen(false);
      toast.info(t('bots.lineUpgrade.reviewChangedSettings'));
    }
  }

  async function submit() {
    if (disabled || formDirty || busy) return;
    setBusy(true);
    try {
      if (refreshRequired) {
        await refreshAfterRollback();
        return;
      }
      const revision = getSavedLineRevision();
      if (!revision) return;
      const result = await httpClient.upgradeLegacyLineBot(botId, revision);
      toast.success(t('bots.lineUpgrade.success'));
      setOpen(false);
      onUpgraded(result.adapter, result.enabled);
    } catch (error) {
      showBotError(error, t('bots.lineUpgrade.error'), t);
      const failure = error as {
        code?: string;
        data?: { configuration_restored?: boolean; runtime_restored?: boolean };
      } | null;
      if (
        failure?.code === 'line_upgrade_failed' &&
        failure.data?.configuration_restored === true &&
        failure.data.runtime_restored === true
      ) {
        await refreshAfterRollback();
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <AlertDialog
      open={open}
      onOpenChange={(next) => {
        if (!busy) setOpen(next);
      }}
    >
      <AlertDialogTrigger asChild>
        <Button
          type="button"
          variant="outline"
          disabled={!updatedAt || disabled}
        >
          {t('bots.lineUpgrade.title')}
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent className="w-[calc(100%-2rem)] rounded-lg">
        <AlertDialogHeader>
          <AlertDialogTitle>{t('bots.lineUpgrade.title')}</AlertDialogTitle>
          <AlertDialogDescription>
            {t('bots.lineUpgrade.description')}
          </AlertDialogDescription>
        </AlertDialogHeader>
        {formDirty && (
          <p className="text-sm text-muted-foreground">
            {t('bots.lineUpgrade.unsavedChanges')}
          </p>
        )}
        {refreshRequired && !busy && (
          <p role="alert" className="text-sm text-muted-foreground">
            {t('bots.lineUpgrade.refreshFailed')}
          </p>
        )}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={busy}>
            {t('common.cancel')}
          </AlertDialogCancel>
          <Button
            type="button"
            onClick={submit}
            disabled={
              (!updatedAt && !refreshRequired) || disabled || formDirty || busy
            }
            aria-busy={busy}
          >
            {busy && <Loader2 className="animate-spin" aria-hidden="true" />}
            {t(refreshRequired ? 'common.refresh' : 'bots.lineUpgrade.confirm')}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
