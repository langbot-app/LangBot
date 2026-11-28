import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { discoverInstance } from '@langbot-harness/core/instance-discovery';

export function InstanceDiscovery({ onVerified }: { onVerified: (instance: Awaited<ReturnType<typeof discoverInstance>>) => void }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const request = useRef<AbortController | undefined>(undefined);
  const [input, setInput] = useState('');
  const [result, setResult] = useState<Awaited<ReturnType<typeof discoverInstance>>>();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => () => request.current?.abort(), []);

  async function validate() {
    if (request.current) return;
    const pending = new AbortController();
    request.current = pending;
    setBusy(true); setFailed(false); setResult(undefined);
    try {
      const result = await discoverInstance(input, AbortSignal.any([pending.signal, AbortSignal.timeout(10_000)]));
      if (result.kind !== 'self') throw new Error('instance_discovery_failed');
      if (!pending.signal.aborted) { setResult(result); onVerified(result); }
    } catch {
      if (!pending.signal.aborted) setFailed(true);
    } finally {
      request.current = undefined;
      if (!pending.signal.aborted) setBusy(false);
    }
  }

  return <form className="card page-enter" onSubmit={event => { event.preventDefault(); void validate(); }}>
    <div className="card-content">
      <label htmlFor="instance-origin">{t('instanceOrigin')}</label>
      <input id="instance-origin" type="url" required placeholder="https://langbot.example.com" value={input}
        disabled={busy || !!result} aria-invalid={failed || undefined}
        onChange={event => { setInput(event.target.value); setResult(undefined); setFailed(false); }} />
      {failed && <p role="alert" className="notice error">{t('instanceDiscoveryFailed')}</p>}
      {result && <p role="status" className="notice">{t('instanceDiscovered', { origin: result.origin })}</p>}
    </div>
    {!result && <div className="card-footer"><button type="submit" className="button outline" disabled={busy}>{t('verifyInstance')}</button></div>}
  </form>;
}
