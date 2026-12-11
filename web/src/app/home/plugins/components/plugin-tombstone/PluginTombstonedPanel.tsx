import { useTranslation } from 'react-i18next';
import { Database, Loader2, PowerOff, RotateCcw } from 'lucide-react';
import type { PluginTombstone } from '@/app/infra/entities/plugin';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { usePluginTombstone } from './PluginTombstoneContext';
import { useFormatDateTime } from './PluginTombstoneNotices';

/** Human-readable unload reason; unknown codes fall back to a generic text. */
export function useTombstoneReason() {
  const { t } = useTranslation();
  return (tombstone: PluginTombstone) =>
    tombstone.reason === 'workspace_idle'
      ? tombstone.idle_days
        ? t('pluginTombstone.reasonIdle', { count: tombstone.idle_days })
        : t('pluginTombstone.reasonIdleGeneric')
      : t('pluginTombstone.reasonOther');
}

/** Replaces settings/docs on the detail page of an unloaded plugin. */
export default function PluginTombstonedPanel({
  author,
  name,
  tombstone,
}: {
  author: string;
  name: string;
  tombstone: PluginTombstone;
}) {
  const { t } = useTranslation();
  const { restore, submitting } = usePluginTombstone();
  const formatDateTime = useFormatDateTime();
  const reason = useTombstoneReason();

  return (
    <Card
      className="border-amber-500/50 bg-amber-500/5"
      data-testid="plugin-tombstoned-panel"
    >
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <PowerOff className="size-4 text-amber-600 dark:text-amber-400" />
          {t('pluginTombstone.status')}
        </CardTitle>
        <CardDescription>
          {t('pluginTombstone.detailDescription')}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
          <dt className="text-muted-foreground">
            {t('pluginTombstone.reasonLabel')}
          </dt>
          <dd>{reason(tombstone)}</dd>
          <dt className="text-muted-foreground">
            {t('pluginTombstone.timeLabel')}
          </dt>
          <dd>{formatDateTime(tombstone.tombstoned_at)}</dd>
        </dl>
        <div className="flex items-start gap-2 rounded-md border bg-background/60 p-3 text-sm text-muted-foreground">
          <Database className="mt-0.5 size-4 shrink-0" />
          <span>{t('pluginTombstone.dataKept')}</span>
        </div>
        <Button
          className="w-full sm:w-auto"
          onClick={() => void restore(author, name)}
          disabled={submitting}
          data-testid="plugin-tombstone-restore"
        >
          {submitting ? <Loader2 className="animate-spin" /> : <RotateCcw />}
          {t('pluginTombstone.restore')}
        </Button>
      </CardContent>
    </Card>
  );
}
