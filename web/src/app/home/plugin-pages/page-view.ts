/** An opaque, page-local bookmark. The iframe cannot change its plugin or destination. */
export function pluginPageView(value: unknown): string | null {
  return typeof value === 'string' && /^[a-zA-Z0-9_-]{0,90}$/.test(value)
    ? value
    : null;
}

export function updatePluginPageView(current: URLSearchParams, value: unknown) {
  const next = pluginPageView(value);
  if (next === null || next === (current.get('view') ?? '')) return null;
  const params = new URLSearchParams(current);
  if (next) params.set('view', next);
  else params.delete('view');
  return params;
}

/** A Page may name a resource, never provide a URL or an action. */
export function pluginResourcePath(kind: unknown, id?: unknown): string | null {
  if (kind === 'schedules' && id === undefined) return '/home/schedules';
  if (
    typeof id !== 'string' ||
    !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)
  )
    return null;

  switch (kind) {
    case 'agent':
      return '/home/agents?id=' + id;
    case 'workflow':
      return '/home/workflows?id=' + id;
    case 'schedules':
      return '/home/schedules?task=' + id;
    default:
      return null;
  }
}

/** Keep the original iframe's view state out of URLs and persistent storage. */
const pageReturns = new Map<string, string>();

export function rememberPluginPage(key: string, value: unknown) {
  pageReturns.delete(key);
  if (typeof value !== 'string' || !value || value.length > 2048) return;
  pageReturns.set(key, value);
  if (pageReturns.size > 32) {
    const oldest = pageReturns.keys().next().value;
    if (oldest !== undefined) pageReturns.delete(oldest);
  }
}

export function pluginPageReturn(key: string) {
  return pageReturns.get(key);
}
