import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Ellipsis,
  Info,
  Laptop,
  Monitor,
  Pencil,
  Plus,
  Unplug,
  X,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { ConnectionDetails, ManageDialog } from './RuntimeDialogs';
import {
  managementActions,
  programList,
  statusKey,
  type RuntimeMachine,
} from './runtimePairing';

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
    <ul className="mt-3 flex flex-wrap gap-2 sm:ms-11">
      {programs.map(({ id, name, status }) => (
        <li key={id}>
          {status === 'approved' && item.online && canCreate ? (
            <Button asChild size="sm" variant="outline" className="shadow-none">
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

function RuntimeActions({
  item,
  workspaceUuid,
  onSaved,
}: {
  item: RuntimeMachine;
  workspaceUuid: string;
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const allowed = managementActions(item);
  const [action, setAction] = useState<keyof typeof allowed | 'details'>();
  const close = () => setAction(undefined);

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            data-testid="runtime-actions"
            variant="ghost"
            size="icon"
            className="size-8 shrink-0 text-muted-foreground"
            aria-label={t('runtimeMachines.actions', { name: item.name })}
          >
            <Ellipsis className="size-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="min-w-40">
          {allowed.edit && (
            <DropdownMenuItem
              data-testid="runtime-edit"
              onSelect={() => setAction('edit')}
            >
              <Pencil />
              {t('common.edit')}
            </DropdownMenuItem>
          )}
          <DropdownMenuItem
            data-testid="runtime-details"
            onSelect={() => setAction('details')}
          >
            <Info />
            {t('runtimeMachines.details')}
          </DropdownMenuItem>
          {(allowed.revoke || allowed.cancel) && <DropdownMenuSeparator />}
          {allowed.revoke && (
            <DropdownMenuItem
              data-testid="runtime-disconnect"
              variant="destructive"
              onSelect={() => setAction('revoke')}
            >
              <Unplug />
              {t('runtimeMachines.revoke')}
            </DropdownMenuItem>
          )}
          {allowed.cancel && (
            <DropdownMenuItem
              variant="destructive"
              onSelect={() => setAction('cancel')}
            >
              <X />
              {t('runtimeMachines.cancelPair')}
            </DropdownMenuItem>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      {action === 'details' ? (
        <ConnectionDetails item={item} onClose={close} />
      ) : action && allowed[action] ? (
        <ManageDialog
          key={action}
          workspaceUuid={workspaceUuid}
          item={item}
          kind={action}
          onClose={close}
          onSaved={() => {
            close();
            onSaved();
          }}
        />
      ) : null}
    </>
  );
}

export default function RuntimeCard({
  item,
  workspaceUuid,
  canCreate,
  sameName,
  onSaved,
}: {
  item: RuntimeMachine;
  workspaceUuid: string;
  sameName: boolean;
  canCreate: boolean;
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const native = item.runtime_id === 'local';
  const Icon = native ? Laptop : Monitor;
  return (
    <article
      aria-label={item.name}
      className="min-w-0 rounded-xl border bg-card p-4 text-card-foreground sm:px-5"
    >
      <header className="flex items-start gap-3">
        <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-muted text-muted-foreground">
          <Icon className="size-4" />
        </span>
        <div className="flex min-h-8 min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-1">
          <h2 className="break-all font-semibold">{item.name}</h2>
          {sameName && (
            <span dir="ltr" className="font-mono text-xs text-muted-foreground">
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
            {t(statusKey(item))}
          </span>
          <span className="text-xs text-muted-foreground">
            {t(
              item.shared
                ? 'runtimeMachines.shared'
                : 'runtimeMachines.private',
            )}
          </span>
          {native && (
            <span className="text-xs text-muted-foreground">
              {t('runtimeMachines.local')}
            </span>
          )}
        </div>
        <RuntimeActions
          item={item}
          workspaceUuid={workspaceUuid}
          onSaved={onSaved}
        />
      </header>
      {(item.status === 'online' || item.status === 'offline') && (
        <Programs item={item} canCreate={canCreate} />
      )}
    </article>
  );
}
