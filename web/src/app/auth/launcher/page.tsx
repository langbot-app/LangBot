import { useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { httpClient } from '@/app/infra/http/HttpClient';
import {
  beginAuthenticatedSession,
  bootstrapWorkspaceSession,
} from '@/app/infra/http';
import { Card, CardContent } from '@/components/ui/card';
import { LoadingSpinner } from '@/components/ui/loading-spinner';
import langbotIcon from '@/app/assets/langbot-logo.webp';

/**
 * Entry point of the LangBot Desktop window. The launcher signs in with the
 * user's LangBot Account in the system browser, then opens this page with a
 * one-time code that carries the same Account session into the window.
 */
export default function DesktopLauncherPage() {
  const navigate = useNavigate();
  const { t } = useTranslation();
  const startedRef = useRef(false);

  useEffect(() => {
    if (startedRef.current) return;
    startedRef.current = true;

    const code = new URLSearchParams(window.location.search).get('code');
    // Drop the code from the address bar and history right away.
    window.history.replaceState(null, '', window.location.pathname);
    if (!code) {
      navigate('/login', { replace: true });
      return;
    }

    (async () => {
      try {
        const session = await httpClient.redeemLauncherCode(code);
        beginAuthenticatedSession(session.token, session.user);
        const result = await bootstrapWorkspaceSession({
          preferredWorkspaceUuid: session.workspace_uuid,
        });
        if (result.status === 'unavailable') {
          navigate('/workspace-unavailable', { replace: true });
        } else if (result.status === 'selection-required') {
          navigate(
            `/workspaces/select?returnTo=${encodeURIComponent('/home')}`,
            {
              replace: true,
            },
          );
        } else {
          navigate('/home', { replace: true });
        }
      } catch {
        // Expired or already used: fall back to the normal sign-in page.
        navigate('/login', { replace: true });
      }
    })();
  }, [navigate]);

  return (
    <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-neutral-900">
      <Card className="w-[400px] shadow-lg dark:shadow-white/10">
        <CardContent className="flex flex-col items-center py-12 space-y-4">
          <img src={langbotIcon} alt="LangBot" className="w-16 h-16" />
          <LoadingSpinner size="lg" text="" />
          <p className="text-sm text-muted-foreground">
            {t('common.desktopLauncherOpening')}
          </p>
        </CardContent>
      </Card>
    </div>
  );
}
