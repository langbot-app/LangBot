import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { discoverInstance } from '@langbot-harness/core/instance-discovery';
import { beginPasswordEnrollment, beginSpaceEnrollment, type PasswordEnrollment } from '@langbot-harness/core/password-enrollment';
import { WorkspaceOAuthSession } from '@langbot-harness/core/oauth-session';
import type { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import { createBindingRpc } from './binding-client';
import { InstanceDiscovery } from './instance-discovery';
import { BrowserHandoff } from './browser-handoff';
import type { BoundInstance } from './registry';

export function DirectBinding({ instances, keys, save, cancel, cloudOrigin }: {
  instances: BoundInstance[]; keys?: BrowserDeviceKeys; cancel: () => void; cloudOrigin?: string;
  save: (instance: BoundInstance, session: WorkspaceOAuthSession, signal: AbortSignal) => Promise<void>;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [verified, setVerified] = useState<Awaited<ReturnType<typeof discoverInstance>>>();
  const [pending, setPending] = useState<PasswordEnrollment>();
  const [workspace, setWorkspace] = useState('');
  const [totp, setTotp] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [browserUrl, setBrowserUrl] = useState<string>();
  const operation = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => operation.current?.abort(), []);

  function hasConflict(instance: NonNullable<typeof verified>) {
    return instances.some(item =>
      (new URL(item.base_url).origin === instance.origin) !== (item.instance_uuid === instance.instanceId));
  }
  const conflict = verified && hasConflict(verified);
  const noAuth = verified && !verified.password && !verified.space;

  async function submit(form?: HTMLFormElement) {
    if (operation.current || (!verified && !cloudOrigin) || !keys || conflict) return;
    const op = new AbortController();
    operation.current = op; setBusy(true); setError(undefined);
    let session: WorkspaceOAuthSession | undefined;
    let savedKeys: PasswordEnrollment | undefined;
    try {
      if (!pending) {
        let instance: NonNullable<typeof verified>;
        try {
          instance = verified ?? await discoverInstance(cloudOrigin!, AbortSignal.any([op.signal, AbortSignal.timeout(10_000)]));
        } catch {
          throw new Error('cloud_unavailable');
        }
        if (cloudOrigin && (instance.kind !== 'cloud' || !instance.space)) throw new Error('cloud_unavailable');
        if (hasConflict(instance)) throw new Error('pin_changed');
        let result: PasswordEnrollment | undefined;
        if (form && instance.password) {
          const data = new FormData(form);
          const password = String(data.get('password') ?? '');
          const totpCode = String(data.get('totp') ?? '').trim();
          for (const name of ['password', 'totp']) {
            const field = form.elements.namedItem(name);
            if (field instanceof HTMLInputElement) field.value = '';
          }
          result = await beginPasswordEnrollment({ ...instance, email: String(data.get('email') ?? ''),
            password, totpCode, signal: AbortSignal.any([op.signal, AbortSignal.timeout(15_000)]) });
        } else if (!form && instance.space) {
          const attempt = await beginSpaceEnrollment({ ...instance, signal: op.signal });
          op.signal.throwIfAborted();
          setBrowserUrl(attempt.url);
          const signal = AbortSignal.any([op.signal, AbortSignal.timeout(Math.max(0, attempt.expiresAt - Date.now()))]);
          while (!result) {
            await new Promise<void>((resolve, reject) => {
              signal.throwIfAborted();
              const abort = () => { clearTimeout(timer); reject(signal.reason); };
              const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, 1500);
              signal.addEventListener('abort', abort, { once: true });
            });
            result = await attempt.poll(signal);
          }
        } else {
          throw new Error('authorization_unavailable');
        }
        op.signal.throwIfAborted();
        const known = instances.find(item => item.instance_uuid === result.binding.instance_uuid);
        if (known && (known.kid !== result.binding.kid || known.pub_ed25519 !== result.binding.pub_ed25519
          || known.pub_x25519 !== result.binding.pub_x25519)) throw new Error('pin_changed');
        setPending(result);
        return;
      }
      if (!pending.workspaces.some(item => item.uuid === workspace)) return;
      if (pending.expiresAt <= Date.now() / 1000) throw new Error('enrollment_expired');
      const { binding, deviceId, deviceKid, deviceKeys } = pending;
      const rpc = await createBindingRpc(binding, { ...deviceKeys, deviceKid },
        () => operation.current === op ? op.signal : undefined, true);
      session = new WorkspaceOAuthSession(rpc, binding.base_url, binding.harness_id, deviceId, workspace);
      await session.signInWithFirstWorkspace(workspace, op.signal);
      if (pending.signedDeviceReceipt) {
        await rpc.enrollDevice(await session.accessToken(), { instanceUuid: binding.instance_uuid,
          deviceId, workspaceUuid: workspace, ...deviceKeys.publicKeys });
      }
      op.signal.throwIfAborted();
      await keys.save(binding, deviceKid, deviceId, deviceKeys);
      savedKeys = pending;
      const { preferred_auth: _, ...identity } = binding;
      await save({ ...identity, deviceId, deviceKid, initialWorkspaceId: workspace,
        accountAuthorized: true, registered_at: Date.now() }, session, op.signal);
      session = undefined;
      savedKeys = undefined;
    } catch (cause) {
      if (!op.signal.aborted) {
        const code = cause instanceof Error ? cause.message : '';
        if (code === 'totp_required' || code === 'totp_invalid_code') setTotp(true);
        setError(['totp_required', 'totp_invalid_code', 'no_workspaces', 'pin_changed', 'enrollment_expired', 'space_account_not_linked', 'cloud_unavailable', 'authorization_unavailable'].includes(code)
          ? code : pending ? 'selection_denied' : form ? 'enrollment_failed' : 'space_exchange_failed');
        if (pending) { setPending(undefined); setWorkspace(''); }
      }
    } finally {
      session?.close();
      if (savedKeys) await keys.remove(savedKeys.binding, savedKeys.deviceKid).catch(() => {});
      operation.current = undefined;
      if (!op.signal.aborted) { setBusy(false); setBrowserUrl(undefined); }
    }
  }

  return <>
    {!cloudOrigin && <InstanceDiscovery onVerified={setVerified} />}
    {(cloudOrigin || verified) && <form className="card page-enter" onSubmit={event => { event.preventDefault(); void submit(event.currentTarget); }}>
      <div className="card-content">
        {conflict ? <p role="alert">{t('directErrors.pin_changed')}</p> : pending ? <>
          <label htmlFor="first-workspace">{t('bindingWorkspace')}</label>
          <select id="first-workspace" required disabled={busy} value={workspace} onChange={event => setWorkspace(event.target.value)}>
            <option value="" disabled>{t('chooseWorkspace')}</option>
            {pending.workspaces.map(item => <option key={item.uuid} value={item.uuid}>{item.name} ({item.role})</option>)}
          </select>
        </> : verified?.password && <>
          <label htmlFor="direct-email">{t('accountLabel')}</label><input id="direct-email" name="email" type="email" autoComplete="username" required disabled={busy} />
          <label htmlFor="direct-password">{t('passwordLabel')}</label><input id="direct-password" name="password" type="password" autoComplete="current-password" required disabled={busy} />
          {totp && <><label htmlFor="direct-totp">{t('totpLabel')}</label><input id="direct-totp" name="totp" inputMode="numeric" autoComplete="one-time-code" maxLength={32} required disabled={busy} /></>}
        </>}
        {!noAuth && !cloudOrigin && !pending && !verified?.space && <p className="availability">{t('spaceUnavailable')}</p>}
        {browserUrl && <BrowserHandoff key={browserUrl} url={browserUrl} space />}
        {!noAuth && !cloudOrigin && !verified?.password && <p className="availability">{t('passwordUnavailable')}</p>}
        {(error || (noAuth && !conflict)) && <p className="notice error" role="alert">{t(`directErrors.${error ?? 'authorization_unavailable'}`)}</p>}
      </div>
      {!conflict && <div className="card-footer">{(verified?.password || pending) && <button className="button" type="submit" disabled={busy || !keys || (!!pending && !workspace)} aria-busy={busy}>
        {busy && <span className="loading-indicator" aria-hidden="true" />}{t(busy ? 'connecting' : pending ? 'connectWorkspace' : 'verifyAccount')}
      </button>}{!pending && (cloudOrigin || verified?.space) && <button type="button" className="button outline" onClick={() => void submit()} disabled={busy || !keys}>{t(busy ? 'connecting' : 'spaceAuthorize')}</button>}</div>}
    </form>}
    <button className="button outline" type="button" onClick={() => { operation.current?.abort(); cancel(); }}>{t('cancelBinding')}</button>
  </>;
}
