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
  formDirty: boolean;
  disabled: boolean;
  onUpgraded: (adapter: 'line-omni', enabled: boolean) => void;
}

export default function LineAdapterUpgrade({
  botId,
  updatedAt,
  formDirty,
  disabled,
  onUpgraded,
}: LineAdapterUpgradeProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [upgrading, setUpgrading] = useState(false);

  async function upgrade() {
    if (!updatedAt || disabled || formDirty || upgrading) return;
    setUpgrading(true);
    try {
      const result = await httpClient.upgradeLegacyLineBot(botId, updatedAt);
      toast.success(t('bots.lineUpgrade.success'));
      setOpen(false);
      onUpgraded(result.adapter, result.enabled);
    } catch (error) {
      showBotError(error, t('bots.lineUpgrade.error'), t);
    } finally {
      setUpgrading(false);
    }
  }

  return (
    <AlertDialog
      open={open}
      onOpenChange={(next) => {
        if (!upgrading) setOpen(next);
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
        <AlertDialogFooter>
          <AlertDialogCancel disabled={upgrading}>
            {t('common.cancel')}
          </AlertDialogCancel>
          <Button
            type="button"
            onClick={upgrade}
            disabled={!updatedAt || disabled || formDirty || upgrading}
            aria-busy={upgrading}
          >
            {upgrading && (
              <Loader2 className="animate-spin" aria-hidden="true" />
            )}
            {t('bots.lineUpgrade.confirm')}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
