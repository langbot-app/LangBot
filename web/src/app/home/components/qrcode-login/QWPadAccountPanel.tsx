import { useEffect, useMemo, useState } from 'react';
import { useFormContext, useWatch } from 'react-hook-form';
import { RefreshCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { QWPadAccountStatus } from '@/app/infra/http/BackendClient';
import { getActiveWorkspaceUuid } from '@/app/infra/http/workspaceContext';
import { Button } from '@/components/ui/button';

type AccountCheck = QWPadAccountStatus | 'tokenRejected' | 'unknown';

export function QWPadAccountDetails({
  account,
}: {
  account: QWPadAccountStatus;
}) {
  const { t } = useTranslation();
  return (
    <>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
        {account.name && (
          <>
            <dt className="text-muted-foreground">
              {t('qwpadLogin.employeeName')}
            </dt>
            <dd className="min-w-0 break-words">{account.name}</dd>
          </>
        )}
        {account.company && (
          <>
            <dt className="text-muted-foreground">{t('qwpadLogin.company')}</dt>
            <dd className="min-w-0 break-words">{account.company}</dd>
          </>
        )}
        {account.alias && (
          <>
            <dt className="text-muted-foreground">
              {t('qwpadLogin.employeeAlias')}
            </dt>
            <dd className="min-w-0 break-words">{account.alias}</dd>
          </>
        )}
        {account.user_id && (
          <>
            <dt className="text-muted-foreground">
              {t('qwpadLogin.employeeId')}
            </dt>
            <dd className="min-w-0 break-all font-mono tabular-nums">
              {account.user_id}
            </dd>
          </>
        )}
      </dl>
      {account.upstream_http_status && (
        <p className="text-xs text-muted-foreground">
          {t('qwpadLogin.upstreamStatus', {
            status: account.upstream_http_status,
          })}
        </p>
      )}
    </>
  );
}

export default function QWPadAccountPanel({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const { control } = useFormContext<Record<string, unknown>>();
  const [tokenValue, apiValue] = useWatch({
    control,
    name: ['access_token', 'api_url'],
  });
  const workspaceUuid =
    useCurrentWorkspace()?.workspace.uuid ?? getActiveWorkspaceUuid();
  const token = typeof tokenValue === 'string' ? tokenValue.trim() : '';
  const origin =
    typeof apiValue === 'string' ? apiValue.trim().replace(/\/$/, '') : '';
  const customOrigin = Boolean(origin && origin !== 'https://api.qwpad.com');
  const valid = /^wxa_[A-Za-z0-9_-]{8,256}$/.test(token);
  const query = useMemo(
    () => ({ token, workspaceUuid }),
    [token, workspaceUuid],
  );
  const [checked, setChecked] = useState<{
    query: typeof query;
    value: AccountCheck;
  }>();
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!active || customOrigin || !valid) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;

    async function check() {
      if (document.hidden) {
        timer = setTimeout(check, 20000);
        return;
      }
      setBusy(true);
      try {
        const value = await backendClient.qwpadAccountStatus(
          query.token,
          query.workspaceUuid,
        );
        if (!disposed) setChecked({ query, value });
      } catch (caught: unknown) {
        const code = (caught as { code?: string })?.code;
        if (!disposed) {
          setChecked({
            query,
            value:
              code === 'token_rejected' || code === 'invalid_token'
                ? 'tokenRejected'
                : 'unknown',
          });
        }
      } finally {
        if (!disposed) {
          setBusy(false);
          timer = setTimeout(check, 20000);
        }
      }
    }

    timer = setTimeout(check, 450);
    const refreshWhenVisible = () => {
      if (!document.hidden) setRefresh((value) => value + 1);
    };
    document.addEventListener('visibilitychange', refreshWhenVisible);
    return () => {
      disposed = true;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', refreshWhenVisible);
    };
  }, [active, customOrigin, query, refresh, valid]);

  const result = checked?.query === query ? checked.value : undefined;
  const account = typeof result === 'object' ? result : undefined;
  let status = account
    ? account.status
    : typeof result === 'string'
      ? result
      : 'checking';
  if (customOrigin) status = 'customStatus';
  else if (!token) status = 'tokenMissing';
  else if (token === '***') status = 'tokenHidden';
  else if (token.startsWith('wxm_')) status = 'managementToken';
  else if (!valid) status = 'tokenRejected';
  else if (account?.bound && status === 'unknown') status = 'boundStatus';

  return (
    <section
      aria-label={t('qwpadLogin.accountStatus')}
      className="space-y-2 rounded-md border px-3 py-2.5"
    >
      <div className="flex min-w-0 items-center justify-between gap-2">
        <p className="text-sm font-medium" role="status">
          {t(
            'qwpadLogin.' +
              (status === 'online' || status === 'offline'
                ? status + 'Status'
                : status),
          )}
        </p>
        {valid && !customOrigin && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={busy || !active}
            onClick={() => setRefresh((value) => value + 1)}
          >
            <RefreshCw
              className={busy ? 'size-3.5 animate-spin' : 'size-3.5'}
            />
            {t('qwpadLogin.refreshStatus')}
          </Button>
        )}
      </div>
      {account && <QWPadAccountDetails account={account} />}
    </section>
  );
}
