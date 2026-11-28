import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import { verifyIndependentPin, verifyTransition } from '@langbot-harness/core/key-rotation';
import { createBindingRpc } from './binding-client';
import type { BoundInstance } from './registry';

type Transition = Awaited<ReturnType<typeof verifyTransition>>;

export function InstanceKeyPanel({ instance, deviceKeys, update }: {
  instance: BoundInstance; deviceKeys: BrowserDeviceKeys;
  update: (previous: BoundInstance, next: BoundInstance) => Promise<void>;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration.rotation' });
  const [transition, setTransition] = useState<Transition>();
  const [status, setStatus] = useState('');
  const [busy, setBusy] = useState(false);
  const pending = useRef<AbortController | undefined>(undefined);
  const verified = useRef<HTMLFormElement>(null);

  async function run(mode: 'check' | 'apply', trusted?: string) {
    if (pending.current || !instance.deviceKid) return;
    const controller = new AbortController();
    pending.current = controller;
    const { signal } = controller;
    setBusy(true);
    setStatus('');
    let phase = 'networkError';
    try {
      const device = await deviceKeys.load(instance, instance.deviceKid);
      if (!device || device.deviceId !== instance.deviceId) throw new Error('device_missing');
      if (mode === 'apply') {
        phase = 'invalidPin';
        if (!trusted || trusted.length > 4096 || (!instance.keyRetired && !transition)) throw new Error('invalid_pin');
        const pin = await verifyIndependentPin(instance, JSON.parse(trusted), transition?.pin);
        const next = { ...instance, ...pin, keyRetired: undefined, rotationAck: transition?.rotationId };
        if (instance.keyRetired) {
          phase = 'networkError';
          const probe = await (await createBindingRpc(next, device, signal)).getKeyRotation();
          if (probe.status !== 200) throw new Error('key_probe_failed');
        }
        signal.throwIfAborted();
        phase = 'storageError';
        await update(instance, next);
        verified.current?.reset();
        setTransition(undefined);
        if (!next.rotationAck) setStatus('recovered');
      } else if (!instance.keyRetired) {
        const rpc = await createBindingRpc(instance, device, signal);
        if (instance.rotationAck) {
          phase = 'ackPending';
          const ack = await rpc.acknowledgeKeyRotation(instance.rotationAck);
          if (ack.status !== 200 || (ack.body as { acknowledged?: boolean } | null)?.acknowledged !== true) {
            throw new Error('key_ack_failed');
          }
          signal.throwIfAborted();
          await update(instance, { ...instance, rotationAck: undefined });
          setStatus('acknowledged');
          return;
        }
        setTransition(undefined);
        const result = await rpc.getKeyRotation();
        if (result.status !== 200) throw new Error('key_probe_failed');
        if (result.body !== null) {
          phase = 'invalidTransition';
          const checked = await verifyTransition(instance, result.body);
          if (!signal.aborted) setTransition(checked);
        } else setStatus('noRotation');
      }
    } catch (error) {
      if (signal.aborted) return;
      if (mode === 'check' && error instanceof Error && error.message === 'key_retired') {
        setTransition(undefined);
        try { await update(instance, { ...instance, keyRetired: true, rotationAck: undefined }); }
        catch { setStatus('storageError'); }
      } else setStatus(phase);
    } finally {
      if (pending.current === controller) { pending.current = undefined; setBusy(false); }
    }
  }

  useEffect(() => () => { pending.current?.abort(); pending.current = undefined; }, []);
  // Retry durable ACKs on reopen; a dropped reply cannot roll the saved pin back.
  useEffect(() => { if (instance.rotationAck) void run('check'); }, [instance.kid, instance.rotationAck]);

  return <section className="card"><div className="card-content">
    <h2>{t('title')}</h2>
    {instance.keyRetired && <p role="alert" className="notice error">{t('retired')}</p>}
    {status && <p role={['networkError', 'invalidPin', 'invalidTransition', 'storageError', 'ackPending'].includes(status) ? 'alert' : 'status'}>{t(status)}</p>}
    {!instance.keyRetired && <button className="button outline" type="button" disabled={busy}
      onClick={() => void run('check')}>{t(instance.rotationAck ? 'retryAck' : 'check')}</button>}
    {(transition || instance.keyRetired) && <form ref={verified} onSubmit={event => {
      event.preventDefault();
      void run('apply', String(new FormData(event.currentTarget).get('pin') ?? ''));
    }}>
      {transition && <p>{t('signed', { kid: transition.pin.kid })}</p>}
      <p className="muted">{t(instance.keyRetired ? 'recoveryHelp' : 'plannedHelp')}</p>
      <label htmlFor="trusted-pin">{t('trustedPin')}</label>
      <textarea id="trusted-pin" name="pin" required maxLength={4096} spellCheck={false} autoComplete="off" disabled={busy} />
      <button className="button" disabled={busy} type="submit">{t('confirm')}</button>
    </form>}
  </div></section>;
}
