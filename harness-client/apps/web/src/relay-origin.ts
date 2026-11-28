/** A deployment may route one exact instance origin through its fixed-upstream relay. */
export function relayFor(baseUrl: string): string | undefined {
  const instance = import.meta.env.VITE_HARNESS_RELAY_INSTANCE_ORIGIN;
  const relay = import.meta.env.VITE_HARNESS_RELAY_ORIGIN;
  if (instance === undefined && relay === undefined) return;
  const httpsOrigin = (value: string | undefined) => {
    if (!value) throw new Error('incomplete_relay_configuration');
    const url = new URL(value);
    if (url.protocol !== 'https:' || url.href !== `${url.origin}/`) throw new Error('invalid_relay_configuration');
    return url.origin;
  };
  const instanceOrigin = httpsOrigin(instance);
  const relayOrigin = httpsOrigin(relay);
  if (new URL(baseUrl).origin === instanceOrigin) return relayOrigin;
}
