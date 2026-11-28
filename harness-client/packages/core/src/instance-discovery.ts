export function instanceOrigin(value: string): string {
  const input = value.trim();
  const url = new URL(input);
  if (!/^https:\/\/[^/?#\\]+\/?$/i.test(input) || url.protocol !== 'https:' || url.username || url.password) {
    throw new Error('invalid_instance_url');
  }
  return url.origin;
}

/** Discovery verifies the HTTPS origin and advertised protocol, not user or device authorization. */
export async function discoverInstance(input: string, signal: AbortSignal, request = fetch) {
  const origin = instanceOrigin(input);
  const response = await request(`${origin}/api/v1/harness/instance`, {
    credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer', signal,
  });
  if (!response.ok) throw new Error('instance_discovery_failed');
  const body = await response.json();
  const data = body?.data;
  if (body?.code !== 0 || data?.protocol !== 'HTS1' || typeof data.instance_uuid !== 'string'
    || !data.instance_uuid.trim() || data.instance_uuid.length > 128 || typeof data.base_url !== 'string'
    || instanceOrigin(data.base_url) !== origin) throw new Error('instance_discovery_failed');
  return { instanceId: data.instance_uuid, origin, password: data.capabilities?.direct_password_enrollment === true,
    space: data.capabilities?.space_authorization === true };
}
