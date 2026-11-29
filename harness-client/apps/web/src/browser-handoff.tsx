import { useTranslation } from 'react-i18next';
import { openUrl } from '@tauri-apps/plugin-opener';
import { useCallback, useEffect, useRef, useState } from 'react';

function isDesktopShell() {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
}

export function BrowserHandoff({ url, space }: { url: string; space?: boolean }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const desktop = isDesktopShell();
  const opened = useRef<string>(undefined);
  const [opening, setOpening] = useState(false);
  const [failed, setFailed] = useState(false);
  const openAuthorization = useCallback(async () => {
    setOpening(true);
    setFailed(false);
    try { await openUrl(url); }
    catch { setFailed(true); }
    finally { setOpening(false); }
  }, [url]);

  useEffect(() => {
    if (!desktop || !space || opened.current === url) return;
    opened.current = url;
    void openAuthorization();
  }, [desktop, space, url, openAuthorization]);

  return <div className="fingerprint">
    <p role="status">{t(space ? (desktop ? 'spaceDesktopWaiting' : 'spaceConsentWaiting') : 'handoffWaiting')}</p>
    {failed && <p className="notice error" role="alert">{t('handoffOpenFailed')}</p>}
    {desktop
      ? <button className="button outline" type="button" disabled={opening} onClick={() => void openAuthorization()}>{t('handoffOpen')}</button>
      : <a className="button outline" href={url} target="_blank" rel="noopener noreferrer">{t('handoffOpen')}</a>}
  </div>;
}
