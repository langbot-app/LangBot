import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import type { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import type { BoundInstance } from './registry';
import type { WorkspaceAccess, WorkspaceAccessClient, WorkspaceOption } from './workspace-access';

type Page = 'instanceOverview' | 'signIn' | 'workspaceProcessor';
const pages: Page[] = ['instanceOverview', 'signIn', 'workspaceProcessor'];

export function AccessPages({ instance, deviceKeys, client, overview, workspacePanel }: {
  instance: BoundInstance; deviceKeys: BrowserDeviceKeys; client?: WorkspaceAccessClient; overview: ReactNode;
  workspacePanel?: ReactNode;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [page, setPage] = useState<Page>('instanceOverview');
  const [access, setAccess] = useState<WorkspaceAccess>();
  const session = useRef<WorkspaceAccess | undefined>(undefined);
  const request = useRef<AbortController | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const available = !!client && !!instance.deviceKid && !!instance.deviceId;
  useEffect(() => () => { request.current?.abort(); session.current?.close(); }, []);

  async function signIn(form: HTMLFormElement) {
    if (!client || !instance.deviceKid || !instance.deviceId || request.current || session.current) return;
    const data = new FormData(form);
    const email = String(data.get('email') ?? '').trim();
    const password = String(data.get('password') ?? '');
    form.reset();
    if (!email || !password) return;
    const pending = new AbortController();
    request.current = pending;
    setBusy(true);
    setError(false);
    try {
      const device = await deviceKeys.load(instance, instance.deviceKid);
      if (pending.signal.aborted) return;
      if (!device || device.deviceId !== instance.deviceId) throw new Error('device_missing');
      const result = await client.signIn({ instance, device, email, password, signal: pending.signal });
      if (pending.signal.aborted) { result.close(); return; }
      session.current = result;
      setAccess(result);
      setPage('workspaceProcessor');
    } catch {
      if (!pending.signal.aborted) setError(true);
    } finally {
      if (!pending.signal.aborted) { request.current = undefined; setBusy(false); }
    }
  }

  return <>
    <nav className="page-tabs" aria-label={t('instanceNavigation')}>
      {pages.filter(key => !workspacePanel || key !== 'signIn').map(key => <button type="button" key={key} aria-current={key === page ? 'page' : undefined} disabled={busy}
        className={key === page ? 'active' : undefined} onClick={() => setPage(key)}>{t(key)}</button>)}
    </nav>
    <div className="page-enter" key={page}>
    {page === 'instanceOverview' && overview}
    {page === 'signIn' && <>
      <div className="page-heading"><h1>{t('signInTitle')}</h1><p>{t('signInDescription', { label: instance.label })}</p></div>
      {!available && <Unavailable />}
      {access ? <button className="button secondary" type="button" onClick={() => {
        session.current?.close(); session.current = undefined; setAccess(undefined);
      }}>{t('signOut')}</button> : <form className="card" onSubmit={event => { event.preventDefault(); void signIn(event.currentTarget); }}>
        <div className="card-content">
          <label htmlFor="account">{t('accountLabel')}</label>
          <input id="account" name="email" type="email" autoComplete="username" required disabled={!available || busy} placeholder={t('accountPlaceholder')} />
          <label htmlFor="password">{t('passwordLabel')}</label>
          <input id="password" name="password" type="password" autoComplete="current-password" required disabled={!available || busy} />
          <p className="muted">{t('credentialsEncrypted')}</p>
          {error && <p role="alert" className="notice error">{t('signInFailed')}</p>}
        </div>
        <div className="card-footer"><span>{!available && t('signInDisabled')}</span><button className="button" type="submit" disabled={!available || busy}>{t(busy ? 'signingIn' : 'signIn')}</button></div>
      </form>}
    </>}
    {page === 'workspaceProcessor' && <>
      <div className="page-heading"><h1>{t('workspaceTitle')}</h1><p>{t('workspaceDescription', { label: instance.label })}</p></div>
      {workspacePanel ?? <>{!available && <Unavailable />}<WorkspacePicker access={access} available={available} /></>}
    </>}
    </div>
  </>;
}

function Unavailable() {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  return <div className="availability" role="status"><span className="availability-dot" />{t('rpcUnavailable')}</div>;
}

function WorkspacePicker({ access, available }: { access?: WorkspaceAccess; available: boolean }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [workspace, setWorkspace] = useState('');
  const [processor, setProcessor] = useState('');
  const [workspaces, setWorkspaces] = useState<readonly WorkspaceOption[]>();
  const [processors, setProcessors] = useState<readonly WorkspaceOption[]>();
  const [listError, setListError] = useState(false);
  const [processorError, setProcessorError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [result, setResult] = useState<'saved' | 'error'>();
  const [saving, setSaving] = useState(false);
  const savingRequest = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => savingRequest.current?.abort(), []);

  useEffect(() => {
    if (!access) return;
    const pending = new AbortController();
    void access.listWorkspaces(pending.signal).then(items => {
      if (!pending.signal.aborted) setWorkspaces(items);
    }).catch(() => { if (!pending.signal.aborted) setListError(true); });
    return () => pending.abort();
  }, [access, retry]);

  useEffect(() => {
    if (!access || !workspace) return;
    const pending = new AbortController();
    void access.listProcessors(workspace, pending.signal).then(items => {
      if (!pending.signal.aborted) setProcessors(items);
    }).catch(() => { if (!pending.signal.aborted) setProcessorError(true); });
    return () => pending.abort();
  }, [access, workspace, retry]);

  async function save() {
    if (!access || savingRequest.current || !workspaces?.some(item => item.id === workspace) || !processors?.some(item => item.id === processor)) return;
    const pending = new AbortController();
    savingRequest.current = pending;
    setSaving(true); setResult(undefined);
    try {
      await access.selectProcessor(workspace, processor, pending.signal);
      if (!pending.signal.aborted) setResult('saved');
    } catch {
      if (!pending.signal.aborted) setResult('error');
    } finally {
      if (!pending.signal.aborted) { savingRequest.current = undefined; setSaving(false); }
    }
  }

  const unavailable = !available ? 'waitingForRpc' : 'waitingForSignIn';
  const placeholder = (items: readonly WorkspaceOption[] | undefined, error: boolean) =>
    !access ? unavailable : error ? 'loadFailed' : !items ? 'loadingOptions' : items.length ? 'chooseOption' : 'emptyOptions';

  return <form className="card" onSubmit={event => { event.preventDefault(); void save(); }}>
    <div className="card-content">
      <label htmlFor="workspace">{t('workspaceLabel')}</label>
      <select id="workspace" value={workspace} disabled={!workspaces?.length || saving} onChange={event => {
        setWorkspace(event.target.value); setProcessors(undefined); setProcessor(''); setProcessorError(false); setResult(undefined);
      }}><option value="">{t(placeholder(workspaces, listError))}</option>{workspaces?.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select>
      <label htmlFor="processor">{t('processorLabel')}</label>
      <select id="processor" value={processor} disabled={!processors?.length || saving} onChange={event => {
        setProcessor(event.target.value); setResult(undefined);
      }}><option value="">{t(access && !workspace ? 'chooseWorkspaceFirst' : placeholder(processors, processorError))}</option>{processors?.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select>
      {!access && <p className="muted">{t('workspaceUnavailable')}</p>}
      {(listError || processorError) && <button type="button" className="button secondary" onClick={() => {
        setWorkspaces(undefined); setProcessors(undefined); setWorkspace(''); setProcessor(''); setListError(false); setProcessorError(false); setRetry(value => value + 1);
      }}>{t('retry')}</button>}
      {result && <p role={result === 'error' ? 'alert' : 'status'} className={`notice ${result === 'error' ? 'error' : 'success'}`}>{t(result === 'saved' ? 'selectionSaved' : 'selectionFailed')}</p>}
    </div>
    <div className="card-footer"><span>{!access && t('selectionDisabled')}</span><button className="button" type="submit" disabled={!access || !workspace || !processor || saving}>{t('saveSelection')}</button></div>
  </form>;
}
