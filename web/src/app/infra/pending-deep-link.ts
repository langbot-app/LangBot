// Deep links that must survive the login / Workspace selection redirects
// (LANG-787: "use this prompt" links from LangBot Space; LANG-816: "use this
// workflow" links). Stored per tab.

const KEY = 'langbot_pending_deep_link';
const TTL_MS = 30 * 60 * 1000;
const DEEP_LINK_PATHS = ['/home/use-prompt', '/home/use-workflow'];

export function rememberDeepLink(pathname: string, search: string): void {
  if (!DEEP_LINK_PATHS.includes(pathname)) return;
  try {
    sessionStorage.setItem(
      KEY,
      JSON.stringify({ path: `${pathname}${search}`, at: Date.now() }),
    );
  } catch {
    // Storage unavailable (private mode); the link still works when signed in.
  }
}

/**
 * Return the remembered link when the user landed somewhere else after
 * signing in, and forget it. Reaching the link itself also clears it.
 */
export function consumeDeepLink(currentPathname: string): string | null {
  let raw: string | null = null;
  try {
    raw = sessionStorage.getItem(KEY);
    if (raw) sessionStorage.removeItem(KEY);
  } catch {
    return null;
  }
  if (!raw) return null;
  try {
    const { path, at } = JSON.parse(raw) as { path?: string; at?: number };
    if (!path || !at || Date.now() - at > TTL_MS) return null;
    const pathname = path.split('?')[0];
    if (pathname === currentPathname || !DEEP_LINK_PATHS.includes(pathname))
      return null;
    return path;
  } catch {
    return null;
  }
}
