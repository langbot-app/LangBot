import { useTranslation } from 'react-i18next';
import { openUrl } from '@tauri-apps/plugin-opener';
import type { MouseEvent } from 'react';
import { openHandoffUrl } from '@langbot-harness/core/browser-handoff';

function isDesktopShell() {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
}

export async function openDesktopAuthorization(url: string) {
  if (isDesktopShell()) await openUrl(url).catch(() => {});
}

export function BrowserHandoff({ url, cloud }: { url: string; cloud?: boolean }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  async function openAuthorization(event: MouseEvent<HTMLAnchorElement>) {
    if (!isDesktopShell()) return;
    event.preventDefault();
    await openHandoffUrl(url, { desktop: true, openExternal: openUrl,
      openWindow: target => { window.open(target, '_blank', 'noopener,noreferrer'); } });
  }
  return <div className="fingerprint">
    <p role="status">{t(cloud ? 'spaceConsentWaiting' : 'handoffWaiting')}</p>
    <a className="button outline" href={url} target="_blank" rel="noopener noreferrer" onClick={openAuthorization}>{t('handoffOpen')}</a>
  </div>;
}
