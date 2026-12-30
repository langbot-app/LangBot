import { useEffect, useState } from 'react';
import { Download, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { AssistantRecordSettings } from '@/app/infra/entities/api';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import {
  SettingRow,
  SettingsGroup,
} from '@/app/home/components/settings-dialog/panel-layout';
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

function revealRecords(element: HTMLElement | null) {
  element?.scrollIntoView({ block: 'nearest' });
}

const RETENTION_CHOICES = [0, 30, 90, 180, 365];
const EXPORT_RANGES = ['7', '30', '90', 'all'] as const;

/** Keeping fewer days than now deletes what is older; keeping forever deletes nothing. */
function shortens(from: number, to: number) {
  return to !== 0 && (from === 0 || to < from);
}

/** How long assistant conversations are kept, where they go, and exporting them. */
export default function AssistantSettingsPanel({
  active,
  focus,
}: {
  active: boolean;
  focus: boolean;
}) {
  const { t } = useTranslation();
  const canManage = (useCurrentWorkspace()?.permissions ?? []).includes(
    'workspace.update',
  );
  const [settings, setSettings] = useState<AssistantRecordSettings | null>(
    null,
  );
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [confirming, setConfirming] = useState<number | null>(null);
  const [range, setRange] = useState<(typeof EXPORT_RANGES)[number]>('30');
  const [exporting, setExporting] = useState(false);

  useEffect(() => {
    if (!active) return;
    let current = true;
    setFailed(false);
    backendClient
      .getAssistantRecordSettings()
      .then((result) => current && setSettings(result))
      .catch(() => current && setFailed(true));
    return () => {
      current = false;
    };
  }, [active]);

  async function save(days: number) {
    setSaving(true);
    try {
      setSettings(await backendClient.setAssistantRecordSettings(days));
      toast.success(t('assistantRecords.saved'));
    } catch {
      toast.error(t('assistantRecords.saveFailed'));
    } finally {
      setSaving(false);
    }
  }

  function choose(value: string) {
    const days = Number(value);
    if (!settings || days === settings.retention_days) return;
    if (shortens(settings.retention_days, days)) setConfirming(days);
    else void save(days);
  }

  async function download() {
    setExporting(true);
    try {
      const since =
        range === 'all'
          ? undefined
          : new Date(Date.now() - Number(range) * 86_400_000).toISOString();
      const blob = await backendClient.exportAssistantRecords({ since });
      if (blob.size === 0) {
        toast.info(t('assistantRecords.empty'));
        return;
      }
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `assistant-records-${new Date().toISOString().slice(0, 10)}.jsonl`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch {
      toast.error(t('assistantRecords.exportFailed'));
    } finally {
      setExporting(false);
    }
  }

  if (failed) {
    return (
      <SettingsGroup title={t('assistantRecords.label')}>
        <p role="alert" className="px-4 py-3 text-sm text-muted-foreground">
          {t('workspace.loadFailed')}
        </p>
      </SettingsGroup>
    );
  }
  if (!settings) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );
  }
  const choices = RETENTION_CHOICES.includes(settings.retention_days)
    ? RETENTION_CHOICES
    : [...RETENTION_CHOICES, settings.retention_days].sort((a, b) =>
        a === 0 ? -1 : b === 0 ? 1 : a - b,
      );
  const daysLabel = (days: number) =>
    days === 0
      ? t('assistantRecords.forever')
      : t('assistantRecords.days', { count: days });

  return (
    <>
      <SettingsGroup
        data-testid="workspace-assistant-records"
        ref={focus ? revealRecords : undefined}
        title={t('assistantRecords.label')}
        hint={t('assistantRecords.description')}
        description={
          <span id="workspace-assistant-records-description">
            {t(
              settings.deployment === 'cloud'
                ? 'assistantRecords.cloudUse'
                : 'assistantRecords.localOnly',
            )}
          </span>
        }
      >
        <SettingRow
          labelId="workspace-assistant-records-label"
          label={t('assistantRecords.keep')}
          hint={t('assistantRecords.keepHelp')}
        >
          <Select
            value={String(settings.retention_days)}
            onValueChange={choose}
            disabled={saving || !canManage}
          >
            <SelectTrigger
              className="w-full sm:w-40"
              aria-label={t('assistantRecords.label')}
              aria-describedby="workspace-assistant-records-description"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {choices.map((days) => (
                <SelectItem key={days} value={String(days)}>
                  {daysLabel(days)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </SettingRow>
        {canManage && (
          <SettingRow
            label={t('assistantRecords.exportLabel')}
            description={t('assistantRecords.exportHint')}
          >
            <Select
              value={range}
              onValueChange={(value) =>
                setRange(value as (typeof EXPORT_RANGES)[number])
              }
              disabled={exporting}
            >
              <SelectTrigger
                className="w-full sm:w-32"
                aria-label={t('assistantRecords.range')}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {EXPORT_RANGES.map((value) => (
                  <SelectItem key={value} value={value}>
                    {value === 'all'
                      ? t('assistantRecords.rangeAll')
                      : t('assistantRecords.rangeDays', {
                          count: Number(value),
                        })}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Button
              type="button"
              variant="outline"
              disabled={exporting}
              onClick={() => void download()}
            >
              {exporting ? <Loader2 className="animate-spin" /> : <Download />}
              {t('assistantRecords.export')}
            </Button>
          </SettingRow>
        )}
      </SettingsGroup>
      <AlertDialog
        open={confirming !== null}
        onOpenChange={(open) => !open && setConfirming(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t('assistantRecords.confirmTitle')}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t('assistantRecords.confirmBody', {
                days: confirming ?? 0,
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                if (confirming !== null) void save(confirming);
                setConfirming(null);
              }}
            >
              {t('common.delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
