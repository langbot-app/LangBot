import type React from 'react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { importInstancePin } from '@langbot-harness/core/registration';
import type { RegistrationLink } from '@langbot-harness/core/registration';
import { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import type { BoundInstance } from './registry';
import { InstanceRegistry } from './registry';
import { AccessPages } from './access-pages';
import type { WorkspaceAccessClient } from './workspace-access';
import type { BindingSession } from './binding-client';
import { WorkspaceDirectory } from './workspace-directory';
import { InstanceKeyPanel } from './instance-key-panel';
import { DirectBinding } from './direct-binding';
import logo from './assets/langbot-logo.webp';

export function App({ accessClient }: {
  accessClient?: WorkspaceAccessClient;
}) {
  const { t, i18n } = useTranslation(undefined, { keyPrefix: 'registration' });
  const language = i18n.resolvedLanguage ?? 'en-US';
  const [registry, setRegistry] = useState<InstanceRegistry>();
  const [deviceKeys, setDeviceKeys] = useState<BrowserDeviceKeys>();
  const [instances, setInstances] = useState<BoundInstance[]>([]);
  const [kind, setKind] = useState<RegistrationLink['kind']>();
  const [adding, setAdding] = useState(false);
  const [notice, setNotice] = useState<{ error: string } | { saved: string }>();
  const [selection, setSelection] = useState<string>();
  const selected = instances.find(instance => instance.instance_uuid === selection);
  const [busy, setBusy] = useState(false);
  const [sessions, setSessions] = useState<Record<string, BindingSession>>({});
  const picker = useRef<HTMLDetailsElement>(null);

  useEffect(() => {
    let active = true;
    let store: InstanceRegistry | undefined;
    let keys: BrowserDeviceKeys | undefined;
    const close = () => { store?.close(); keys?.close(); };
    void (async () => {
      store = await InstanceRegistry.open();
      if (!active) return close();
      keys = await BrowserDeviceKeys.open();
      if (!active) return close();
      const saved = await store.list();
      if (!active) return;
      setRegistry(store);
      setDeviceKeys(keys);
      const authorized = saved.filter(instance => instance.accountAuthorized === true);
      setInstances(authorized);
      setSelection(authorized[0]?.instance_uuid);
    })().catch(error => { close(); if (active) setNotice({ error: friendly(error) }); });
    return () => { active = false; close(); };
  }, []);

  useEffect(() => { document.documentElement.lang = language; }, [language]);
  useEffect(() => {
    const clearFragment = () => { if (location.hash) history.replaceState(null, '', location.pathname + location.search); };
    clearFragment();
    window.addEventListener('hashchange', clearFragment);
    return () => window.removeEventListener('hashchange', clearFragment);
  }, []);

  function cancel() {
    setAdding(false); setKind(undefined); setNotice(undefined);
  }

  async function saveBinding(instance: BoundInstance, session: BindingSession, signal: AbortSignal) {
    if (!registry || !deviceKeys) throw new Error('registry_unavailable');
    await registry.save(instance, signal);
    const id = instance.instance_uuid;
    const previous = instances.find(item => item.instance_uuid === id);
    sessions[id]?.close();
    if (previous?.deviceKid) void deviceKeys.remove(previous, previous.deviceKid).catch(() => {});
    setSessions(previous => ({ ...previous, [id]: session }));
    setInstances(previous => [...previous.filter(item => item.instance_uuid !== id), instance]);
    setKind(undefined); setAdding(false); setSelection(id); setNotice({ saved: instance.label });
  }

  async function remove(instance: BoundInstance) {
    if (!registry || !deviceKeys || busy) return;
    setBusy(true);
    setNotice(undefined);
    try {
      if (instance.deviceKid) await deviceKeys.remove(instance, instance.deviceKid);
      await registry.remove(instance.instance_uuid);
      sessions[instance.instance_uuid]?.close();
      setSessions(previous => {
        const next = { ...previous };
        delete next[instance.instance_uuid];
        return next;
      });
      const remaining = instances.filter(item => item.instance_uuid !== instance.instance_uuid);
      setInstances(remaining);
      if (selection === instance.instance_uuid) setSelection(remaining[0]?.instance_uuid);
    } catch (error) {
      setNotice({ error: friendly(error) });
    } finally {
      setBusy(false);
    }
  }

  async function updatePin(previous: BoundInstance, next: BoundInstance) {
    if (!registry) throw new Error('registry_unavailable');
    await registry.updatePin(previous, next);
    if (previous.kid !== next.kid || next.keyRetired) {
      sessions[previous.instance_uuid]?.close();
      setSessions(current => {
        const result = { ...current };
        delete result[previous.instance_uuid];
        return result;
      });
    }
    setInstances(current => current.map(item => item.instance_uuid === previous.instance_uuid
      && item.harness_id === previous.harness_id ? next : item));
  }

  const failed = notice && 'error' in notice;
  const feedback = notice && <p className={failed ? 'notice error' : 'notice success'} role={failed ? 'alert' : 'status'}>
    {'error' in notice ? t(notice.error) : t('saved', { label: notice.saved })}
  </p>;

  return <main className="shell">
    <header className="topbar">
      <img className="brand-logo" src={logo} alt="" width={32} height={32} />
      <div className="brand-copy"><strong>LangBot Harness</strong><span>{t('subtitle')}</span></div>
      <label className="language"><span className="sr-only">{t('language')}</span><select value={language} onChange={event => void i18n.changeLanguage(event.target.value)}><option value="en-US">English</option><option value="zh-Hans">简体中文</option></select></label>
    </header>
    <details className="instance-picker" ref={picker} onKeyDown={event => { if (event.key === 'Escape') { event.currentTarget.open = false; event.currentTarget.querySelector('summary')?.focus(); } }}>
      <summary><ServerIcon /><span>{selected?.label ?? t('noInstance')}</span><span aria-hidden="true">⌃</span></summary>
      <div className="instance-menu">
        <div className="section-label">{t('instances')} <span className="count">{instances.length}</span></div>
        {instances.length ? <ul className="instance-list">{instances.map(instance => <li className="instance-row" key={instance.instance_uuid}>
          <button type="button" className="instance-select" aria-current={selected === instance ? 'true' : undefined} onClick={() => { cancel(); setSelection(instance.instance_uuid); if (picker.current) picker.current.open = false; }}>
            <span className="instance-icon"><ServerIcon /></span>
            <span className="instance-copy"><strong>{instance.label}</strong><span>{instance.kind === 'cloud' ? t('cloud') : new URL(instance.base_url).host}</span></span>
          </button>
          <button type="button" className="icon-button" disabled={busy} title={t('remove', { label: instance.label })} aria-label={t('remove', { label: instance.label })} onClick={() => void remove(instance)}><XIcon /></button>
        </li>)}</ul> : <p className="empty-hint">{t('empty')}</p>}
        <button type="button" className="add-binding" onClick={() => { if (!adding) setAdding(true); if (picker.current) picker.current.open = false; }}>＋ {t('addBinding')}</button>
      </div>
    </details>
      <section className={`content${!selected || adding ? ' onboarding' : ''}`}>
        {selected && deviceKeys && !adding ? <>
          {!selected.keyRetired && !selected.rotationAck ? <AccessPages key={`${selected.instance_uuid}:${selected.harness_id}:${selected.deviceKid}:${selected.kid}`} instance={selected}
            deviceKeys={deviceKeys} client={accessClient} workspacePanel={selected.deviceKid && selected.deviceId
              ? <WorkspaceDirectory instance={selected} deviceKeys={deviceKeys} session={sessions[selected.instance_uuid]}
                  onSession={session => setSessions(previous => ({ ...previous, [selected.instance_uuid]: session }))}
                  onReconnect={() => { setKind('self'); setAdding(true); }} /> : undefined}
            overview={<><InstanceDetails instance={selected} deviceKeys={deviceKeys} />
              <BindingSessionStatus key={selected.harness_id} session={sessions[selected.instance_uuid]} /></>} />
            : <InstanceDetails instance={selected} deviceKeys={deviceKeys} />}
          {selected.deviceId && selected.deviceKid && <InstanceKeyPanel key={selected.harness_id}
            instance={selected} deviceKeys={deviceKeys} update={updatePin} />}
          {feedback}
        </> : !kind ? <div className="card onboarding-card">
          <div className="card-content">
            <img src={logo} width={48} height={48} alt="" />
            <div className="page-heading"><h1>LangBot Harness</h1><p>{t('chooseService')}</p></div>
            <button className="button" type="button" onClick={() => { setKind('cloud'); setAdding(true); }}>{t('cloudEntry')} <ArrowRightIcon /></button>
            <button className="button outline" type="button" onClick={() => { setKind('self'); setAdding(true); }}>{t('selfEntry')} <ArrowRightIcon /></button>
            {feedback}
          </div>
        </div> : <>
        <div className="page-heading"><h1>{t(kind === 'cloud' ? 'cloudBind' : 'selfBind')}</h1><p>{t(kind === 'cloud' ? 'cloudHelp' : 'selfHelp')}</p></div>
        {kind === 'self' ? <DirectBinding instances={instances} keys={registry ? deviceKeys : undefined} save={saveBinding} cancel={cancel} />
          : <div className="card"><div className="card-content"><p role="status">{t('spaceUnavailable')}</p></div>
            <div className="card-footer"><button type="button" className="button outline" onClick={cancel}>{t('cancelBinding')}</button></div></div>}
        </>}
      </section>
  </main>;
}

function BindingSessionStatus({ session }: { session?: BindingSession }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [state, setState] = useState<'refreshing' | 'refreshed' | 'failed'>();
  async function refresh() {
    if (!session || state === 'refreshing' || state === 'failed') return;
    setState('refreshing');
    try {
      await session.accessToken({ refresh: true });
      await session.accessToken();
      setState('refreshed');
    } catch { setState('failed'); }
  }
  return <section className="card"><div className="card-content">
    <p role="status">{t(state ?? (session ? 'bindingSessionReady' : 'bindingSessionAbsent'))}</p>
    {session && <button type="button" className="button outline" disabled={state === 'refreshing' || state === 'failed'}
      onClick={() => void refresh()}>{t('refreshBindingSession')}</button>}
  </div></section>;
}

function InstanceDetails({ instance, deviceKeys }: { instance: BoundInstance; deviceKeys: BrowserDeviceKeys }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [state, setState] = useState<{ fingerprint: string; ready: boolean } | 'error'>();
  useEffect(() => {
    let active = true;
    void Promise.all([importInstancePin(instance), instance.deviceKid ? deviceKeys.load(instance, instance.deviceKid) : undefined])
      .then(([pin, device]) => { if (active) setState({ fingerprint: pin.fingerprint.toUpperCase().match(/.{1,4}/g)!.join(' '), ready: !!device && device.deviceId === instance.deviceId }); })
      .catch(() => { if (active) setState('error'); });
    return () => { active = false; };
  }, [instance, deviceKeys]);
  return <>
    <div className="page-heading"><h1>{instance.label}</h1><p>{new URL(instance.base_url).host}</p></div>
    <section className="card"><div className="card-content" aria-live="polite">
      {!state ? <p>{t('checking')}</p> : state === 'error' ? <p className="notice error">{t('errors.generic')}</p> : <>
        <div className="fingerprint"><span>{t('fingerprint')}</span><code>{state.fingerprint}</code></div>
        <p className={state.ready ? 'notice success' : 'notice error'}>{t(state.ready ? 'deviceReady' : 'deviceMissing')}</p>
      </>}
    </div></section>
  </>;
}

// Lucide icon paths (ISC), the icon set used by LangBot WebUI.
function Icon({ children }: { children: React.ReactNode }) {
  return <svg className="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{children}</svg>;
}
const XIcon = () => <Icon><path d="M18 6 6 18" /><path d="m6 6 12 12" /></Icon>;
const ArrowRightIcon = () => <Icon><path d="M5 12h14" /><path d="m12 5 7 7-7 7" /></Icon>;
const ServerIcon = () => <Icon><rect width="20" height="8" x="2" y="2" rx="2" ry="2" /><rect width="20" height="8" x="2" y="14" rx="2" ry="2" /><line x1="6" x2="6.01" y1="6" y2="6" /><line x1="6" x2="6.01" y1="18" y2="18" /></Icon>;

function friendly(error: unknown): string {
  const message = error instanceof Error ? error.message : 'unexpected_error';
  const labels: Record<string, string> = {
    registration_link_expired: 'errors.expired',
    invalid_registration_link: 'errors.invalid',
    invalid_instance_url: 'errors.invalid',
    registration_requires_secure_transport: 'errors.insecure',
    registration_failed_403: 'errors.refused',
    device_enrollment_unavailable: 'errors.enrollment',
    binding_kind_mismatch: 'errors.kindMismatch',
    invalid_grant: 'errors.invalidCredentials',
    workspace_forbidden: 'errors.workspaceForbidden',
    oauth_handoff_unavailable: 'errors.handoffUnavailable',
    oauth_handoff_expired: 'errors.handoffExpired',
    cloud_access_denied: 'errors.cloudDenied',
  };
  return Object.hasOwn(labels, message) ? labels[message]! : 'errors.generic';
}
