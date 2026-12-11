import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  ArrowUpRight,
  Clock,
  Loader2,
  PowerOff,
  RotateCcw,
  X,
} from 'lucide-react';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import { usePluginTombstone } from './PluginTombstoneContext';

/**
 * BCP 47 tag for `Intl` from the WebUI language (stored as e.g. `zh_Hans`,
 * which `Intl` rejects); `undefined` falls back to the browser locale.
 */
function intlLocale(language: string | undefined): string | undefined {
  if (!language) return undefined;
  const tag = language.replace(/_/g, '-');
  try {
    return Intl.getCanonicalLocales(tag)[0];
  } catch {
    return undefined;
  }
}

/** Absolute local date/time in the WebUI language. */
export function useFormatDateTime() {
  const { i18n } = useTranslation();
  return (iso: string | null | undefined) => {
    if (!iso) return '';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return iso;
    return date.toLocaleString(intlLocale(i18n.language), {
      dateStyle: 'medium',
      timeStyle: 'short',
    });
  };
}

/** "in 2 days" / "in 5 hours" relative to now (future only). */
function useFormatRelative() {
  const { i18n } = useTranslation();
  return (iso: string) => {
    const diff = new Date(iso).getTime() - Date.now();
    const rtf = new Intl.RelativeTimeFormat(intlLocale(i18n.language), {
      numeric: 'auto',
    });
    const hours = Math.round(diff / 3_600_000);
    if (Math.abs(hours) >= 24) return rtf.format(Math.round(hours / 24), 'day');
    if (Math.abs(hours) >= 1) return rtf.format(hours, 'hour');
    return rtf.format(Math.max(1, Math.round(diff / 60_000)), 'minute');
  };
}

/**
 * Persistent notice on the installed-plugins page while the Workspace's plan
 * unloads plugins after N idle days. Hidden when the policy is `null` (paid
 * plans, OSS defaults); the upgrade CTA only appears with an `upgrade_url`.
 */
export function PluginIdlePolicyNotice({ className }: { className?: string }) {
  const { t } = useTranslation();
  const { info } = usePluginTombstone();
  const formatDateTime = useFormatDateTime();
  const formatRelative = useFormatRelative();
  const policy = info?.policy;
  if (!policy) return null;

  const days = policy.idle_tombstone_days;
  const due = new Date(policy.tombstone_eligible_at).getTime() <= Date.now();

  return (
    <Alert
      className={cn(
        'flex flex-col gap-3 sm:flex-row sm:items-center',
        className,
      )}
      data-testid="plugin-idle-policy-notice"
    >
      <div className="flex min-w-0 flex-1 gap-3">
        <Clock className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
        <div className="min-w-0 space-y-1">
          <AlertTitle className="line-clamp-none">
            {t('pluginTombstone.policyTitle', { count: days })}
          </AlertTitle>
          <AlertDescription className="block">
            <p>{t('pluginTombstone.policyDescription', { count: days })}</p>
            <p className="mt-1 text-xs">
              {due
                ? t('pluginTombstone.policyDue')
                : t('pluginTombstone.policyEta', {
                    time: formatDateTime(policy.tombstone_eligible_at),
                    relative: formatRelative(policy.tombstone_eligible_at),
                  })}
              {policy.upgrade_url && (
                <>{t('pluginTombstone.paidPlansUnaffected')}</>
              )}
            </p>
          </AlertDescription>
        </div>
      </div>
      {policy.upgrade_url && (
        <Button
          asChild
          size="sm"
          className="shrink-0 self-start sm:self-center"
        >
          <a
            href={policy.upgrade_url}
            target="_blank"
            rel="noopener noreferrer"
          >
            {t('pluginTombstone.upgradePlan')}
            <ArrowUpRight />
          </a>
        </Button>
      )}
    </Alert>
  );
}

/** Batch entry on the installed-plugins page: count + "Restore all". */
export function PluginTombstoneSummary({ className }: { className?: string }) {
  const { t } = useTranslation();
  const { tombstoned, idleDays, restoreAll, submitting } = usePluginTombstone();
  if (tombstoned.length === 0) return null;

  return (
    <Alert
      className={cn(
        'flex flex-col gap-3 border-amber-500/50 bg-amber-500/5 sm:flex-row sm:items-center',
        className,
      )}
      data-testid="plugin-tombstone-summary"
    >
      <div className="flex min-w-0 flex-1 gap-3">
        <PowerOff className="mt-0.5 size-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div className="min-w-0 space-y-1">
          <AlertTitle className="line-clamp-none">
            {t('pluginTombstone.summaryTitle', { count: tombstoned.length })}
          </AlertTitle>
          <AlertDescription className="block">
            {idleDays
              ? t('pluginTombstone.summaryDescription', { days: idleDays })
              : t('pluginTombstone.dataKept')}
          </AlertDescription>
        </div>
      </div>
      <Button
        size="sm"
        className="shrink-0 self-start sm:self-center"
        onClick={() => void restoreAll()}
        disabled={submitting}
        data-testid="plugin-tombstone-restore-all"
      >
        {submitting ? <Loader2 className="animate-spin" /> : <RotateCcw />}
        {t('pluginTombstone.restoreAll')}
      </Button>
    </Alert>
  );
}

/**
 * Workspace-wide, dismissible banner after plugins were unloaded for
 * inactivity. Shown above every page except the installed list itself, which
 * carries the same information and the restore actions.
 */
export function PluginTombstoneBanner({ className }: { className?: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { info, tombstoned, idleDays, dismissNotice } = usePluginTombstone();
  const formatDateTime = useFormatDateTime();
  if (!info?.notice_at || tombstoned.length === 0) return null;

  return (
    <Alert
      className={cn(
        'flex flex-col gap-3 border-amber-500/50 bg-amber-50 pr-10 dark:bg-amber-950/30 sm:flex-row sm:items-center',
        className,
      )}
      data-testid="plugin-tombstone-banner"
    >
      <div className="flex min-w-0 flex-1 gap-3">
        <PowerOff className="mt-0.5 size-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div className="min-w-0 space-y-1">
          <AlertTitle className="line-clamp-none">
            {t('pluginTombstone.bannerTitle', { count: tombstoned.length })}
          </AlertTitle>
          <AlertDescription className="block">
            {idleDays
              ? t('pluginTombstone.bannerDescription', {
                  time: formatDateTime(info.notice_at),
                  days: idleDays,
                  count: tombstoned.length,
                })
              : t('pluginTombstone.dataKept')}
            {info.policy?.upgrade_url && (
              <>{t('pluginTombstone.paidPlansUnaffected')}</>
            )}
          </AlertDescription>
        </div>
      </div>
      <Button
        size="sm"
        variant="outline"
        className="shrink-0 self-start sm:self-center"
        onClick={() => navigate('/home/extensions')}
      >
        <RotateCcw />
        {t('pluginTombstone.goRestore')}
      </Button>
      <Button
        variant="ghost"
        size="icon"
        className="absolute right-1.5 top-1.5 size-7 text-muted-foreground"
        aria-label={t('pluginTombstone.dismiss')}
        onClick={() => void dismissNotice()}
      >
        <X />
      </Button>
    </Alert>
  );
}
