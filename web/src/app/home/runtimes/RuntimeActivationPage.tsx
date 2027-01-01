import { useEffect, useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Building2,
  CheckCircle2,
  ChevronDown,
  Laptop,
  Loader2,
  Unplug,
} from 'lucide-react';
import {
  backendClient,
  isSupportAdminSession,
  useCurrentWorkspace,
  useWorkspaceBootstrap,
} from '@/app/infra/http';
import { runtimeActivationLink } from '@/app/infra/pending-deep-link';
import WorkspaceSwitcher from '@/app/home/components/workspace-settings/WorkspaceSwitcher';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { api, programs, validName } from './runtimePairing';

type Device = {
  name: string;
  display_code: string;
  expires_in: number;
  programs: string[];
  installable: string[];
};

type Result = 'approved' | 'denied';

export default function RuntimeActivationPage() {
  const { pathname, hash } = useLocation();
  const current = useCurrentWorkspace();
  const workspaces = useWorkspaceBootstrap();
  const { t } = useTranslation();
  if (!current) return null;
  const { workspace, membership, permissions } = current;
  const name = (
    <>
      <Building2 className="size-4 shrink-0 text-blue-500" />
      <span className="truncate">{workspace.name}</span>
    </>
  );
  return (
    <div className="h-full overflow-y-auto">
      <section className="mx-auto grid w-full max-w-xl gap-5 px-4 py-6 sm:py-10">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-xl font-semibold">
            {t('runtimeMachines.connect')}
          </h1>
          {workspaces.length > 1 ? (
            <WorkspaceSwitcher
              trigger={
                <Button
                  variant="outline"
                  size="sm"
                  aria-label={t('workspace.switchWorkspace')}
                  className="max-w-full"
                >
                  {name}
                  <ChevronDown />
                </Button>
              }
            />
          ) : (
            <span className="inline-flex min-w-0 items-center gap-2 text-sm">
              {name}
            </span>
          )}
        </div>
        {permissions.includes('runtime.operate') && !isSupportAdminSession() ? (
          <Confirmation
            key={[
              workspace.uuid,
              membership.uuid,
              current.placement_generation,
              hash,
            ].join('/')}
            workspaceUuid={workspace.uuid}
            code={runtimeActivationLink(pathname, hash) ? hash.slice(1) : ''}
          />
        ) : (
          <p role="alert">{t('runtimeMachines.forbidden')}</p>
        )}
      </section>
    </div>
  );
}

function Confirmation({
  workspaceUuid,
  code,
}: {
  workspaceUuid: string;
  code: string;
}) {
  const { t } = useTranslation();
  const [device, setDevice] = useState<Device>();
  const [invalid, setInvalid] = useState(!code);
  const [selected, setSelected] = useState<string[]>([]);
  const [shared, setShared] = useState(false);
  const [saving, setSaving] = useState(false);
  const [result, setResult] = useState<Result>();
  useEffect(() => {
    if (!code) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const start = Date.now();
    void backendClient
      .post<Device>(
        api + '/device/inspect',
        { user_code: code },
        { workspaceUuid, signal: controller.signal },
      )
      .then((info) => {
        if (controller.signal.aborted) return;
        if (
          !validName(info.name) ||
          !/^[A-Z0-9]{4}-[A-Z0-9]{4}$/.test(info.display_code) ||
          !Number.isInteger(info.expires_in) ||
          info.expires_in <= 0 ||
          info.expires_in > 300 ||
          !Array.isArray(info.programs) ||
          !Array.isArray(info.installable) ||
          ![...info.programs, ...info.installable].every((id) =>
            Object.hasOwn(programs, id),
          )
        ) {
          setInvalid(true);
          return;
        }
        setDevice(info);
        timer = window.setTimeout(
          () => setInvalid(true),
          start + info.expires_in * 1000 - Date.now(),
        );
      })
      .catch(() => {
        if (!controller.signal.aborted) setInvalid(true);
      });
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [code, workspaceUuid]);

  async function submit(approve: boolean) {
    if (!device || invalid || saving || result) return;
    setSaving(true);
    try {
      const response = await backendClient.post<{ status: Result }>(
        api + '/device/confirm',
        {
          user_code: code,
          approve,
          programs: approve ? selected : [],
          shared: approve && shared,
        },
        { workspaceUuid },
      );
      if (response.status !== (approve ? 'approved' : 'denied')) {
        setInvalid(true);
        return;
      }
      setResult(response.status);
      // Remove the consumed challenge from browser history.
      if (window.location.hash === '#' + code)
        window.history.replaceState(
          window.history.state,
          '',
          window.location.pathname,
        );
    } catch {
      setInvalid(true);
    } finally {
      setSaving(false);
    }
  }

  if (result || invalid) {
    const Icon = result === 'approved' ? CheckCircle2 : Unplug;
    return (
      <div className="grid justify-items-start gap-4 rounded-xl border p-5">
        <Icon className="size-7 text-blue-500" />
        <p
          data-testid="runtime-result"
          role={invalid && !result ? 'alert' : 'status'}
        >
          {t(
            result === 'approved'
              ? 'runtimeMachines.approvedHint'
              : result === 'denied'
                ? 'runtimeMachines.denied'
                : 'runtimeMachines.invalid',
          )}
        </p>
        <Button asChild>
          <Link data-testid="runtime-open" replace to="/home/runtimes">
            {t('runtimeMachines.open')}
          </Link>
        </Button>
      </div>
    );
  }
  if (!device)
    return (
      <Loader2
        aria-label={t('common.loading')}
        className="mx-auto size-5 animate-spin"
      />
    );
  const choices = [...device.programs, ...device.installable];
  return (
    <>
      <div className="grid gap-3 rounded-xl border bg-muted/30 p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="inline-flex min-w-0 items-center gap-2">
            <Laptop className="size-5 shrink-0 text-blue-500" />
            <bdi className="break-all font-medium">{device.name}</bdi>
          </div>
          <code
            data-testid="runtime-display-code"
            className="rounded-md border bg-background px-3 py-1.5 text-lg font-semibold tracking-widest"
            dir="ltr"
          >
            {device.display_code}
          </code>
        </div>
        <p className="text-sm text-muted-foreground">
          {t('runtimeMachines.verify')}
        </p>
      </div>
      <fieldset disabled={saving} className="grid min-w-0 gap-3">
        <legend className="mb-1 text-sm font-medium">
          {t('runtimeMachines.programs')}
        </legend>
        <p className="text-sm text-muted-foreground">
          {t('runtimeMachines.trustHint')}
        </p>
        {choices.length ? (
          <div className="divide-y rounded-xl border">
            {choices.map((id) => (
              <label
                key={id}
                className="flex cursor-pointer items-center gap-3 px-4 py-3 text-sm hover:bg-muted/40"
              >
                <input
                  type="checkbox"
                  data-testid={'runtime-program-' + id}
                  className="size-4 shrink-0 accent-blue-500"
                  checked={selected.includes(id)}
                  onChange={(event) =>
                    setSelected(
                      event.target.checked
                        ? [...selected, id]
                        : selected.filter((key) => key !== id),
                    )
                  }
                />
                <span className="flex flex-1 flex-wrap items-center justify-between gap-x-3 gap-y-1">
                  <span className="font-medium">{programs[id]}</span>
                  {device.installable.includes(id) && (
                    <span className="text-xs text-muted-foreground">
                      {t('runtimeMachines.prepare')}
                    </span>
                  )}
                </span>
              </label>
            ))}
          </div>
        ) : (
          <p className="text-sm">{t('runtimeMachines.none')}</p>
        )}
        <div className="mt-1">
          <div className="flex items-center justify-between gap-3">
            <label htmlFor="runtime-share" className="text-sm font-medium">
              {t('runtimeMachines.share')}
            </label>
            <Switch
              data-testid="runtime-share"
              id="runtime-share"
              checked={shared}
              onCheckedChange={setShared}
            />
          </div>
          <p className="mt-1 text-xs text-muted-foreground">
            {t(
              shared
                ? 'runtimeMachines.sharedHint'
                : 'runtimeMachines.privateHint',
            )}
          </p>
        </div>
      </fieldset>
      <div className="flex flex-wrap justify-end gap-2 border-t pt-4">
        <Button
          data-testid="runtime-deny"
          variant="outline"
          disabled={saving}
          onClick={() => void submit(false)}
        >
          {t('runtimeMachines.deny')}
        </Button>
        <Button
          data-testid="runtime-confirm"
          disabled={saving}
          onClick={() => void submit(true)}
        >
          {t(
            selected.length
              ? 'runtimeMachines.confirm'
              : 'runtimeMachines.only',
          )}
        </Button>
      </div>
    </>
  );
}
