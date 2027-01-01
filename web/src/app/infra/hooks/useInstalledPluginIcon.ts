import { useEffect, useState } from 'react';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';

type IconEntry = {
  references: number;
  url: string | null;
  request: Promise<string | null>;
};

const icons = new Map<string, IconEntry>();

function iconKey(
  workspace: string | undefined,
  author: string,
  name: string,
  revision: string,
) {
  return JSON.stringify([workspace, author, name, revision]);
}

// The sidebar and cards share one authenticated request. A filter change can
// unmount all cards without releasing icons still used by the sidebar.
export function acquirePluginIcon(
  workspace: string | undefined,
  author: string,
  name: string,
  revision = '',
) {
  const key = iconKey(workspace, author, name, revision);
  let entry = icons.get(key);
  if (!entry) {
    const next: IconEntry = {
      references: 0,
      url: null,
      request: backendClient
        .getAuthenticatedPluginIconURL(author, name, workspace)
        .catch(() => null)
        .then((url) => {
          if (!url || !next.references) {
            if (url) URL.revokeObjectURL(url);
            icons.delete(key);
            return null;
          }
          next.url = url;
          return url;
        }),
    };
    icons.set(key, next);
    entry = next;
  }
  const icon = entry;
  icon.references++;
  return {
    request: icon.request,
    release() {
      if (--icon.references === 0 && icon.url) {
        icons.delete(key);
        URL.revokeObjectURL(icon.url);
      }
    },
  };
}

export function useInstalledPluginIcon(
  author?: string | null,
  name?: string | null,
  marketplaceURL?: string | null,
  revision = '',
): string | null {
  const workspace = useCurrentWorkspace()?.workspace.uuid;
  const key =
    author && name ? iconKey(workspace, author, name, revision) : null;
  const [, setResolved] = useState<string | null>(null);
  useEffect(() => {
    if (marketplaceURL || !key || !author || !name) return;
    const icon = acquirePluginIcon(workspace, author, name, revision);
    let active = true;
    void icon.request.then((url) => {
      if (active && url) setResolved(url);
    });
    return () => {
      active = false;
      icon.release();
    };
  }, [workspace, key, author, name, revision, marketplaceURL]);

  if (marketplaceURL) return marketplaceURL;
  if (!key) return null;
  return icons.get(key)?.url ?? null;
}
