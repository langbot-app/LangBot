import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Laptop,
  Monitor,
  Pencil,
  Plus,
  Unplug,
  UserRound,
  Users,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { uiLocale } from '@/i18n/locale';
import { programList, type RuntimeMachine } from './runtimePairing';

export function RuntimeBindings({ item }: { item: RuntimeMachine }) {
  const { t } = useTranslation();
  return (
    <div className="space-y-2 text-xs">
      <p className="text-muted-foreground">
        {t('runtimeMachines.impact', {
          agents: item.agents.length,
          pipelines: item.pipelines.length,
          runs: item.active_runs,
        })}
      </p>
      <div className="flex flex-wrap gap-2 empty:hidden">
        {(['agents', 'pipelines'] as const).map((group) =>
          item[group].map(({ uuid, name }) => (
            <Link
              key={group + uuid}
              className="max-w-full break-all rounded-md border bg-background px-2 py-1 hover:underline"
              to={`/home/${group}?id=${encodeURIComponent(uuid)}`}
            >
              {name}
            </Link>
          )),
        )}
      </div>
    </div>
  );
}

function Programs({
  item,
  canCreate,
}: {
  item: RuntimeMachine;
  canCreate: boolean;
}) {
  const { t } = useTranslation();
  const programs = programList(item);
  if (!programs.length) return null;
  return (
    <ul className="flex flex-wrap gap-2 border-t p-4 sm:px-5">
      {programs.map(({ id, name, status }) => (
        <li key={id}>
          {status === 'approved' && item.online && canCreate ? (
            <Button asChild size="sm" variant="outline">
              <Link
                to={
                  '/home/agents?id=new&runner=' +
                  encodeURIComponent(`runtime:${item.runtime_id}/${id}`)
                }
                title={t('runtimeMachines.create')}
                aria-label={t('runtimeMachines.create') + ' · ' + name}
              >
                {name}
                <Plus className="size-3.5 text-blue-500" />
              </Link>
            </Button>
          ) : (
            <span className="inline-flex min-h-8 flex-wrap items-center gap-2 rounded-md bg-muted px-3 text-sm">
              {name}
              {status !== 'approved' && (
                <span className="text-xs text-muted-foreground">
                  {t(`runtimeMachines.${status}`)}
                </span>
              )}
            </span>
          )}
        </li>
      ))}
    </ul>
  );
}

export default function RuntimeCard({
  item,
  canCreate,
  onAction,
  sameName,
}: {
  item: RuntimeMachine;
  sameName: boolean;
  canCreate: boolean;
  onAction: (kind: 'edit' | 'revoke' | 'cancel') => void;
}) {
  const { t } = useTranslation();
  const native = item.runtime_id === 'local';
  const active = item.status === 'online' || item.status === 'offline';
  const last = item.last_seen ? new Date(item.last_seen) : null;
  const Icon = native ? Laptop : Monitor;
  const Scope = item.shared ? Users : UserRound;
  return (
    <article
      aria-label={item.name}
      className="min-w-0 overflow-hidden rounded-xl border bg-card text-card-foreground shadow-sm"
    >
      <header className="flex flex-wrap items-center justify-between gap-3 bg-muted/30 p-4 sm:px-5">
        <div className="flex min-w-0 flex-1 basis-60 items-center gap-3">
          <span className="rounded-lg border bg-background p-2">
            <Icon className="size-5" />
          </span>
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <h2 className="break-all font-semibold">{item.name}</h2>
              {sameName && (
                <span
                  dir="ltr"
                  className="font-mono text-xs text-muted-foreground"
                >
                  #{item.runtime_id.slice(-8)}
                </span>
              )}
              <span className="inline-flex items-center gap-1.5 text-xs">
                <span
                  className={
                    item.online
                      ? 'size-2 rounded-full bg-emerald-500'
                      : 'size-2 rounded-full bg-muted-foreground/50'
                  }
                />
                {t(
                  item.status === 'expired'
                    ? 'runtimeMachines.expiredStatus'
                    : `runtimeMachines.${item.status}`,
                )}
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              <span className="inline-flex items-center gap-1">
                <Scope className="size-3.5" />
                {t(
                  item.shared
                    ? 'runtimeMachines.shared'
                    : 'runtimeMachines.private',
                )}
              </span>
              {native && <span>{t('runtimeMachines.local')}</span>}
              {item.lbctl_version && (
                <span className="break-all">lbctl {item.lbctl_version}</span>
              )}
              {!item.online && last && Number.isFinite(last.getTime()) && (
                <span>
                  {t('runtimeMachines.lastSeen', {
                    time: last.toLocaleString(uiLocale()),
                  })}
                </span>
              )}
            </div>
          </div>
        </div>
        {item.manageable && (
          <div className="flex flex-wrap gap-1">
            {(item.status === 'pending' || item.status === 'expired') && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => onAction('cancel')}
              >
                {t('runtimeMachines.cancelPair')}
              </Button>
            )}
            {item.paired && active && (
              <>
                {item.mine && (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => onAction('edit')}
                  >
                    <Pencil />
                    {t('common.edit')}
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="ghost"
                  className="text-destructive"
                  onClick={() => onAction('revoke')}
                >
                  <Unplug />
                  {t('runtimeMachines.revoke')}
                </Button>
              </>
            )}
          </div>
        )}
      </header>
      {active && <Programs item={item} canCreate={canCreate} />}
      {(item.agents.length > 0 ||
        item.pipelines.length > 0 ||
        item.active_runs > 0) && (
        <footer className="border-t px-4 py-3 sm:px-5">
          <RuntimeBindings item={item} />
        </footer>
      )}
    </article>
  );
}
