import type { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import type { RegistrationLink } from '@langbot-harness/core/registration';
import { importInstancePin, registerDeviceDirect } from '@langbot-harness/core/registration';
import { Hts1HttpRpcTransport } from '@langbot-harness/core/rpc-transport';
import { WorkspaceOAuthSession } from '@langbot-harness/core/oauth-session';
import { relayFor } from './relay-origin';

export type BindingMethod = { kind: 'cloud' } | { kind: 'self'; email: string; password: string; workspaceId: string };
export type BindingSession = Pick<WorkspaceOAuthSession,
  'accessToken' | 'close' | 'workspaceId' | 'listWorkspaces' | 'selectWorkspace' | 'listProcessors' | 'getExecutionDetail'>;

type Identity = Parameters<typeof importInstancePin>[0] & { base_url: string; harness_id: string };
type Device = NonNullable<Awaited<ReturnType<BrowserDeviceKeys['load']>>>;
type BrowserHandoff = { url: string; expiresAt: number };
type ShowHandoff = (handoff: BrowserHandoff) => void;

function waitForPoll(expiresAt: number, signal: AbortSignal): Promise<void> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const abort = () => { clearTimeout(timer); reject(signal.reason); };
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', abort);
      resolve();
    }, Math.max(0, Math.min(1500, expiresAt - Date.now())));
    signal.addEventListener('abort', abort, { once: true });
  });
}

export async function createBindingRpc(identity: Identity, device: Pick<Device, 'deviceKid' | 'clientStaticKey' | 'clientSigningKey'>,
  signal?: AbortSignal | (() => AbortSignal | undefined), direct = false) {
  const currentSignal = () => typeof signal === 'function' ? signal() : signal;
  const pin = await importInstancePin(identity);
  currentSignal()?.throwIfAborted();
  return new Hts1HttpRpcTransport({ baseUrl: identity.base_url, harnessId: identity.harness_id,
    deviceKid: device.deviceKid, kid: identity.kid }, { ...pin, ...device, relayOrigin: direct ? undefined : relayFor(identity.base_url),
    fetch: (input, init) => {
      const active = currentSignal();
      return fetch(input, { ...init, signal: active && init?.signal ? AbortSignal.any([active, init.signal]) : active ?? init?.signal });
    },
  });
}

export async function openBindingSession(identity: Identity, device: Device, method: Extract<BindingMethod, {kind: 'self'}>,
  signal: AbortSignal, showHandoff?: ShowHandoff) {
  const pin = await importInstancePin(identity);
  signal.throwIfAborted();
  let bindingSignal: AbortSignal | undefined = signal;
  const rpc = new Hts1HttpRpcTransport({ baseUrl: identity.base_url, harnessId: identity.harness_id,
    deviceKid: device.deviceKid, kid: identity.kid }, { ...pin, ...device, relayOrigin: relayFor(identity.base_url),
    fetch: (input, init) => fetch(input, { ...init,
      signal: bindingSignal && init?.signal ? AbortSignal.any([bindingSignal, init.signal]) : init?.signal }),
  });
  const session = new WorkspaceOAuthSession(rpc, identity.base_url, identity.harness_id, device.deviceId, method.workspaceId);
  try {
    const result = await session.signIn(method.email, method.password);
    signal.throwIfAborted();
    if (result.state === 'handoff') {
      if (!showHandoff) throw new Error('oauth_handoff_unavailable');
      showHandoff({ url: result.url, expiresAt: result.expiresAt });
      do {
        await waitForPoll(result.expiresAt, signal);
        signal.throwIfAborted();
      } while (await session.pollHandoff() === 'pending');
      signal.throwIfAborted();
    }
    bindingSignal = undefined;
    return session;
  } catch (error) {
    session.close();
    throw error;
  }
}

/** Resolve only after account authorization (including any browser handoff), server
 * binding finalization and local device-key storage. Close or reject on cancellation.
 * Do not persist the link or use the legacy link-only redemption as completion. */
export interface BindingClient {
  bind(input: { link: RegistrationLink; method: BindingMethod; deviceKeys: BrowserDeviceKeys; signal: AbortSignal;
    showHandoff?: ShowHandoff }):
    Promise<{ harness_id: string; deviceId: string; deviceKid: string; session?: BindingSession }>;
  discard?(link: RegistrationLink): Promise<void>;
}

type Enrollment = Awaited<ReturnType<typeof registerDeviceDirect>>;

/** A failed password can be corrected without redeeming the one-time link again. */
export class SelfHostedBindingClient implements BindingClient {
  private readonly pending = new WeakMap<RegistrationLink, { enrollment: Enrollment; deviceKeys: BrowserDeviceKeys }>();

  async discard(link: RegistrationLink): Promise<void> {
    const pending = this.pending.get(link);
    this.pending.delete(link);
    if (pending) await pending.deviceKeys.remove(pending.enrollment, pending.enrollment.deviceKid);
  }

  async bind({ link, method, deviceKeys, signal, showHandoff }: Parameters<BindingClient['bind']>[0]) {
    if (method.kind !== 'self' || link.kind !== 'self') throw new Error('binding_kind_mismatch');
    signal.throwIfAborted();
    const enrollment = this.pending.get(link)?.enrollment ?? await registerDeviceDirect(link, deviceKeys, signal);
    this.pending.set(link, { enrollment, deviceKeys });
    try {
      signal.throwIfAborted();
      const keys = await deviceKeys.load(enrollment, enrollment.deviceKid);
      if (!keys || keys.deviceId !== enrollment.deviceId) throw new Error('device_missing');
      const session = await openBindingSession(enrollment, keys, method, signal, showHandoff);
      this.pending.delete(link);
      return { harness_id: enrollment.harness_id, deviceId: enrollment.deviceId, deviceKid: enrollment.deviceKid, session };
    } catch (error) {
      if (signal.aborted) await this.discard(link);
      throw error;
    }
  }
}
