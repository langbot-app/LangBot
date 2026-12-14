import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { CheckCircle2, Loader2, Tablet } from 'lucide-react';
import { backendClient } from '@/app/infra/http';
import type {
  QWPadLoginAction,
  QWPadLoginPayload,
  QWPadLoginResult,
} from '@/app/infra/http/BackendClient';
import { getActiveWorkspaceUuid } from '@/app/infra/http/workspaceContext';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { QWPadAccountDetails } from './QWPadAccountPanel';

const TERMINAL = new Set(['online', 'failed', 'expired', 'cancelled']);
type Network = 'direct' | 'http' | 'socks5';

interface Props {
  initialToken: string;
  apiUrl: string;
  onClose: () => void;
  onSuccess: (token: string) => void;
}

export default function QWPadLoginDialog({
  initialToken,
  apiUrl,
  onClose,
  onSuccess,
}: Props) {
  const { t } = useTranslation();
  const [workspaceUuid] = useState(getActiveWorkspaceUuid);
  const [token, setToken] = useState(initialToken);
  const [network, setNetwork] = useState<Network>('direct');
  const [proxyHost, setProxyHost] = useState('');
  const [proxyPort, setProxyPort] = useState('');
  const [proxyUsername, setProxyUsername] = useState('');
  const [proxyPassword, setProxyPassword] = useState('');
  const [result, setResult] = useState<QWPadLoginResult>();
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const active = useRef(true);
  const activeSession = useRef<string | undefined>(undefined);

  const origin = apiUrl.trim().replace(/\/$/, '');
  const customOrigin = Boolean(origin && origin !== 'https://api.qwpad.com');
  const session = result?.session;
  const networkLocked = busy || Boolean(session);
  const status = result?.status;
  const expired = status === 'expired' || status === 'failed';
  const showCode = status === 'confirmation' || status === 'verification';

  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
      if (activeSession.current) {
        const session = activeSession.current;
        activeSession.current = undefined;
        void backendClient
          .qwpadLogin('cancel', { session }, workspaceUuid)
          .catch(() => {});
      }
    };
  }, [workspaceUuid]);

  const request = useCallback(
    async (action: QWPadLoginAction, body: QWPadLoginPayload) => {
      setBusy(true);
      try {
        const next = await backendClient.qwpadLogin(
          action,
          body,
          workspaceUuid,
        );
        if (!active.current) {
          if (action === 'start' && next.session) {
            void backendClient
              .qwpadLogin('cancel', { session: next.session }, workspaceUuid)
              .catch(() => {});
          }
          return;
        }
        activeSession.current = next.session;
        setResult(action === 'cancel' ? undefined : next);
        setError('');
      } catch (caught: unknown) {
        if (!active.current) return;
        const failure = caught as { code?: string; msg?: string };
        if (['session_ended', 'token_rejected'].includes(failure?.code ?? '')) {
          setResult((current) =>
            current
              ? {
                  ...current,
                  status: 'expired',
                  qr: null,
                  verification_qr: null,
                }
              : current,
          );
        }
        if (action === 'cancel' && failure?.code === 'session_ended') {
          activeSession.current = undefined;
          setResult(undefined);
          setError('');
        } else {
          setError(failure?.msg || t('qwpadLogin.requestFailed'));
        }
      } finally {
        if (active.current) setBusy(false);
      }
    },
    [t, workspaceUuid],
  );

  useEffect(() => {
    if (busy || !session || !status || TERMINAL.has(status)) return;
    const timer = setTimeout(
      () => {
        void request('status', { session });
      },
      error ? 6500 : 2500,
    );
    return () => clearTimeout(timer);
  }, [busy, error, request, session, status]);

  function start() {
    if (busy || customOrigin) return;
    if (!/^wxa_[A-Za-z0-9_-]{8,256}$/.test(token.trim())) {
      setError(t('qwpadLogin.tokenFormat'));
      return;
    }
    const body: QWPadLoginPayload = { token: token.trim(), device: 'pad' };
    if (network !== 'direct') {
      const port = Number(proxyPort);
      if (
        !proxyHost.trim() ||
        !/^\d{1,5}$/.test(proxyPort) ||
        port < 1 ||
        port > 65535
      ) {
        setError(t('qwpadLogin.proxyAddressRequired'));
        return;
      }
      if (proxyPassword && !proxyUsername.trim()) {
        setError(t('qwpadLogin.proxyUsernameRequired'));
        return;
      }
      body.proxy = {
        type: network,
        host: proxyHost.trim(),
        port,
        username: proxyUsername.trim(),
        password: proxyPassword,
      };
    }
    void request('start', body);
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t('qwpadLogin.title')}</DialogTitle>
          <DialogDescription>{t('qwpadLogin.description')}</DialogDescription>
        </DialogHeader>
        {customOrigin ? (
          <p className="text-sm text-muted-foreground">
            {t('qwpadLogin.customOrigin')}
          </p>
        ) : (
          <div className="space-y-4">
            <div className="space-y-2">
              <Label htmlFor="qwpad-login-token">{t('qwpadLogin.token')}</Label>
              <Input
                id="qwpad-login-token"
                type="password"
                autoComplete="off"
                spellCheck={false}
                maxLength={260}
                placeholder="wxa_…"
                value={token}
                disabled={busy || Boolean(session)}
                onChange={(event) => setToken(event.target.value)}
              />
            </div>
            <div className="flex items-center justify-between rounded-md border px-3 py-2 text-sm">
              <span className="font-medium">{t('qwpadLogin.device')}</span>
              <span className="flex items-center gap-2">
                <Tablet className="size-4" aria-hidden /> Pad
              </span>
            </div>
            <div className="space-y-2">
              <Label htmlFor="qwpad-login-network">
                {t('qwpadLogin.network')}
              </Label>
              <Select
                disabled={networkLocked}
                value={network}
                onValueChange={(value) => {
                  setNetwork(value as Network);
                  setError('');
                }}
              >
                <SelectTrigger id="qwpad-login-network" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="direct">
                    {t('qwpadLogin.direct')}
                  </SelectItem>
                  <SelectItem value="http">
                    {t('qwpadLogin.httpProxy')}
                  </SelectItem>
                  <SelectItem value="socks5">
                    {t('qwpadLogin.socks5Proxy')}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
            {network !== 'direct' && (
              <fieldset
                disabled={networkLocked}
                className="space-y-3 rounded-md border p-3"
              >
                <div className="grid grid-cols-[minmax(0,1fr)_7rem] gap-3">
                  <div className="space-y-2">
                    <Label htmlFor="qwpad-proxy-host">
                      {t('qwpadLogin.proxyHost')}
                    </Label>
                    <Input
                      id="qwpad-proxy-host"
                      autoComplete="off"
                      spellCheck={false}
                      maxLength={253}
                      value={proxyHost}
                      onChange={(event) => setProxyHost(event.target.value)}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="qwpad-proxy-port">
                      {t('qwpadLogin.proxyPort')}
                    </Label>
                    <Input
                      id="qwpad-proxy-port"
                      autoComplete="off"
                      inputMode="numeric"
                      maxLength={5}
                      value={proxyPort}
                      onChange={(event) => setProxyPort(event.target.value)}
                    />
                  </div>
                </div>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="space-y-2">
                    <Label htmlFor="qwpad-proxy-username">
                      {t('qwpadLogin.proxyUsername')}
                    </Label>
                    <Input
                      id="qwpad-proxy-username"
                      autoComplete="off"
                      maxLength={512}
                      value={proxyUsername}
                      onChange={(event) => setProxyUsername(event.target.value)}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="qwpad-proxy-password">
                      {t('qwpadLogin.proxyPassword')}
                    </Label>
                    <Input
                      id="qwpad-proxy-password"
                      type="password"
                      autoComplete="off"
                      maxLength={512}
                      value={proxyPassword}
                      onChange={(event) => setProxyPassword(event.target.value)}
                    />
                  </div>
                </div>
                <p className="text-xs text-muted-foreground">
                  {t('qwpadLogin.proxyHint')}
                </p>
              </fieldset>
            )}
            {(result?.qr || result?.verification_qr) && (
              <img
                className="mx-auto size-52 rounded-lg bg-white p-2"
                src={result.verification_qr || result.qr || ''}
                alt={t('qwpadLogin.qrAlt')}
              />
            )}
            {status && status !== 'cancelled' && (
              <p className="flex items-center gap-2 text-sm" role="status">
                {status === 'online' && (
                  <CheckCircle2 className="size-4 text-green-600" />
                )}
                {t(
                  result?.account?.bound && status === 'binding'
                    ? 'qwpadLogin.boundStatus'
                    : `qwpadLogin.${status}`,
                )}
              </p>
            )}
            {result?.account && (
              <QWPadAccountDetails account={result.account} />
            )}
            {showCode && session && (
              <div className="space-y-2">
                <Label htmlFor="qwpad-login-code">{t('qwpadLogin.code')}</Label>
                <div className="flex items-center gap-2">
                  <Input
                    id="qwpad-login-code"
                    value={code}
                    disabled={busy}
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    maxLength={6}
                    onChange={(event) => setCode(event.target.value)}
                  />
                  <Button
                    type="button"
                    variant="outline"
                    disabled={busy || !/^[0-9]{6}$/.test(code)}
                    onClick={() => {
                      void request('verify', { session, code });
                      setCode('');
                    }}
                  >
                    {t('qwpadLogin.submitCode')}
                  </Button>
                </div>
              </div>
            )}
            {status === 'verification' &&
              session &&
              !result?.verification_qr && (
                <Button
                  type="button"
                  variant="outline"
                  disabled={busy}
                  onClick={() => void request('secondary', { session })}
                >
                  {t('qwpadLogin.secondary')}
                </Button>
              )}
            {error && (
              <p className="text-sm text-destructive" role="alert">
                {error}
              </p>
            )}
          </div>
        )}
        <DialogFooter>
          {status === 'online' ? (
            <Button
              type="button"
              onClick={() => {
                onSuccess(token.trim());
                onClose();
              }}
            >
              {t('qwpadLogin.useAccount')}
            </Button>
          ) : (
            <>
              <Button type="button" variant="outline" onClick={onClose}>
                {t('common.close')}
              </Button>
              {!customOrigin && !session && (
                <Button type="button" disabled={busy} onClick={start}>
                  {busy && <Loader2 className="size-4 animate-spin" />}
                  {t('qwpadLogin.start')}
                </Button>
              )}
              {expired && session && (
                <Button
                  type="button"
                  disabled={busy}
                  onClick={() => void request('cancel', { session })}
                >
                  {t('qwpadLogin.retry')}
                </Button>
              )}
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
