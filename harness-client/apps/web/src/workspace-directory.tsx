import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import { openBindingSession, type BindingSession } from './binding-client';
import type { BoundInstance } from './registry';
import type { WorkspaceOption } from './workspace-access';
import { ProcessorChat } from './processor-chat';
import { BrowserHandoff } from './browser-handoff';

export function WorkspaceDirectory({ instance, deviceKeys, session, onSession, onReconnect }: {
  instance: BoundInstance; deviceKeys: BrowserDeviceKeys;
  session?: BindingSession; onSession: (value: BindingSession) => void; onReconnect: () => void;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [items, setItems] = useState<readonly WorkspaceOption[]>();
  const [active, setActive] = useState(session?.workspaceId ?? '');
  const [candidate, setCandidate] = useState(active);
  const [retry, setRetry] = useState(0);
  const [busy, setBusy] = useState(false);
  const [handoffUrl, setHandoffUrl] = useState<string>();
  const [error, setError] = useState<'loadFailed' | 'selectionFailed' | 'signInFailed' | 'errors.handoffExpired' | 'errors.handoffUnavailable'>();
  const request = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => request.current?.abort(), []);
  useEffect(() => {
    if (!session) return;
    const pending = new AbortController();
    void session.listWorkspaces(pending.signal).then(value => {
      const current = session.workspaceId;
      setActive(current); setCandidate(current); setItems(value);
    }).catch(() => { if (!pending.signal.aborted) setError('loadFailed'); });
    return () => pending.abort();
  }, [session, retry]);

  async function signIn(form: HTMLFormElement) {
    if (request.current || !instance.deviceKid) return;
    const formData = new FormData(form);
    const value = (key: string) => String(formData.get(key) ?? '');
    const method = { kind: 'self' as const, email: value('email').trim(), password: value('password'), workspaceId: instance.initialWorkspaceId };
    const password = form.elements.namedItem('password');
    if (password instanceof HTMLInputElement) password.value = '';
    if (!method.email || !method.password || !method.workspaceId) return;
    const pending = new AbortController();
    request.current = pending; setBusy(true); setError(undefined);
    try {
      const device = await deviceKeys.load(instance, instance.deviceKid);
      if (!device || device.deviceId !== instance.deviceId) throw new Error('device_missing');
      const next = await openBindingSession(instance, device, { ...method, workspaceId: method.workspaceId }, pending.signal, ({ url }) => setHandoffUrl(url));
      if (pending.signal.aborted) next.close();
      else onSession(next);
    } catch (err) {
      if (!pending.signal.aborted) setError(err instanceof Error && err.message === 'oauth_handoff_expired'
        ? 'errors.handoffExpired' : err instanceof Error && err.message === 'oauth_handoff_unavailable'
          ? 'errors.handoffUnavailable' : 'signInFailed');
    } finally {
      if (request.current === pending) { request.current = undefined; setHandoffUrl(undefined); setBusy(false); }
    }
  }

  async function select() {
    if (!session || request.current || !items?.some(item => item.id === candidate) || active === candidate) return;
    const pending = new AbortController();
    request.current = pending; setBusy(true); setError(undefined);
    try {
      await session.selectWorkspace(candidate, pending.signal);
      if (!pending.signal.aborted) setActive(session.workspaceId);
    } catch { if (!pending.signal.aborted) setError('selectionFailed'); }
    finally { request.current = undefined; if (!pending.signal.aborted) setBusy(false); }
  }

  const current = items?.find(item => item.id === active);
  if (instance.kind === 'cloud' && !session) return <>
    <p role="status">{t('bindingSessionAbsent')}</p>
    <button type="button" className="button outline" onClick={onReconnect}>{t('spaceAuthorize')}</button>
  </>;
  if (!session && !instance.initialWorkspaceId) return <button type="button" className="button outline" onClick={onReconnect}>{t('selfBind')}</button>;
  return <><form className="card" onSubmit={event => {
    event.preventDefault();
    if (session) void select(); else void signIn(event.currentTarget);
  }}>
    <div className="card-content">
      {session ? <>
        <label htmlFor="directory-workspace">{t('workspaceLabel')}</label>
        <select id="directory-workspace" disabled={busy || !items?.length} value={items?.length ? candidate : ''}
          onChange={event => { setCandidate(event.target.value); setError(undefined); }}>
          {!items?.length && <option value="">{t(error ? 'loadFailed' : items ? 'emptyOptions' : 'loadingOptions')}</option>}
          {items?.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
        </select>
        {current && <p role="status">{t('activeWorkspace', { label: current.label })}</p>}
        {error === 'loadFailed' && <button type="button" className="button outline" onClick={() => { setError(undefined); setRetry(retry + 1); }}>{t('retry')}</button>}
      </> : <>
        <p role="status">{t('bindingSessionAbsent')}</p>
        <label htmlFor="resume-email">{t('accountLabel')}</label><input id="resume-email" name="email" type="email" autoComplete="username" required disabled={busy} />
        <label htmlFor="resume-password">{t('passwordLabel')}</label><input id="resume-password" name="password" type="password" autoComplete="current-password" required disabled={busy} />
        <button type="button" className="button outline" disabled={busy} onClick={onReconnect}>{t('chooseWorkspace')}</button>
      </>}
      {handoffUrl && <BrowserHandoff url={handoffUrl} />}
      {error && <p className="notice error" role="alert">{t(error)}</p>}
    </div>
    <div className="card-footer">{handoffUrl && <button type="button" className="button outline"
      onClick={() => request.current?.abort()}>{t('handoffCancel')}</button>}
      <button type="submit" className="button" disabled={busy || (!!session && (!candidate || candidate === active))}>
      {t(session ? 'switchWorkspace' : 'signIn')}</button></div>
  </form>
  {session && current && !busy && <ProcessorChat key={active} instance={instance} deviceKeys={deviceKeys} session={session} />}
  </>;
}
