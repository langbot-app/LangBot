import {
  pluginPageView,
  updatePluginPageView,
  pluginResourcePath,
  rememberPluginPage,
  pluginPageReturn,
} from './page-view';
import { Button } from '@/components/ui/button';
import EntityLoadState from '@/components/EntityLoadState';
import LoadErrorState from '@/components/LoadErrorState';
import { useCurrentWorkspace } from '@/app/infra/http';
import {
  Link,
  Navigate,
  useLocation,
  useNavigate,
  useSearchParams,
} from 'react-router-dom';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useEffect, useRef, useState, useCallback } from 'react';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useTranslation } from 'react-i18next';
import { useTheme } from '@/components/providers/theme-provider';
import { useAuthenticatedPluginAsset } from '@/hooks/useAuthenticatedPluginResource';

/**
 * Plugin page that renders a plugin-provided HTML page in an iframe.
 * URL format: /home/plugin-pages?id=author/name/pageId
 *
 * The iframe communicates with the parent via postMessage:
 *
 * Parent → iframe:
 *   { type: 'langbot:context', theme: 'light'|'dark', language: 'zh-Hans'|'en-US' }
 *
 * iframe → Parent:
 *   { type: 'langbot:api', requestId: string, endpoint: string, method: string, body?: any }
 *
 * Parent → iframe (response):
 *   { type: 'langbot:api:response', requestId: string, data?: any, error?: string }
 */
export default function PluginPagesPage() {
  const [searchParams] = useSearchParams();
  const id = searchParams.get('id');
  const { t } = useTranslation();
  const { setDetailEntityName, pluginPages, refreshPlugins } = useSidebarData();
  const [lookupCompleteForId, setLookupCompleteForId] = useState<string | null>(
    null,
  );

  // Find the matching page for breadcrumb
  const page = pluginPages.find((p) => p.id === id);

  useEffect(() => {
    setDetailEntityName(page?.name ?? id ?? '');
    return () => setDetailEntityName(null);
  }, [page, id, setDetailEntityName]);

  useEffect(() => {
    if (!id || page) return;
    let cancelled = false;
    setLookupCompleteForId(null);
    refreshPlugins().finally(() => {
      if (!cancelled) setLookupCompleteForId(id);
    });
    return () => {
      cancelled = true;
    };
  }, [id, page, refreshPlugins]);

  if (!id) {
    return <Navigate to="/home/extensions" replace />;
  }

  // Parse "author/name/pageId"
  const parts = id.split('/');
  if (parts.length < 3 || (!page && lookupCompleteForId === id)) {
    return (
      <div
        role="alert"
        className="flex h-full flex-col items-center justify-center gap-3 text-center"
      >
        <p className="text-sm font-medium">{t('pluginPages.invalidPage')}</p>
        <Button asChild variant="outline">
          <Link to="/home/extensions" replace>
            {t('plugins.installed')}
          </Link>
        </Button>
      </div>
    );
  }

  if (!page) return <EntityLoadState />;

  const author = parts[0];
  const pluginName = parts[1];
  const assetPath = page.path;
  const pageId = page.pageId;

  return (
    <PluginPageIframe
      key={id}
      author={author}
      pluginName={pluginName}
      pagePath={assetPath}
      pageId={pageId}
    />
  );
}

function PluginPageIframe({
  author,
  pluginName,
  pagePath,
  pageId,
}: {
  author: string;
  pluginName: string;
  pagePath: string;
  pageId: string;
}) {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const location = useLocation();
  const workspaceId = useCurrentWorkspace()?.workspace.uuid;
  const returnKey = JSON.stringify([
    workspaceId,
    author,
    pluginName,
    pageId,
    location.key,
  ]);
  const pageView = pluginPageView(params.get('view')) ?? '';
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const [loadedAssetUrl, setLoadedAssetUrl] = useState('');
  const { resolvedTheme } = useTheme();
  const { t, i18n } = useTranslation();
  const { url: assetUrl, error: assetError } = useAuthenticatedPluginAsset(
    author,
    pluginName,
    pagePath,
  );
  const loading = !assetUrl || loadedAssetUrl !== assetUrl;

  // Send context (theme + language) to iframe
  // Use '*' as targetOrigin because sandboxed iframe has opaque (null) origin
  const sendContext = useCallback(() => {
    const iframe = iframeRef.current;
    if (iframe?.contentWindow) {
      iframe.contentWindow.postMessage(
        {
          type: 'langbot:context',
          theme: resolvedTheme,
          language: i18n.language,
          pageView,
          pageReturnState: pluginPageReturn(returnKey),
          resourceNavigation: true,
        },
        '*',
      );
    }
  }, [resolvedTheme, i18n.language, pageView, returnKey]);

  // Re-send context when theme or language changes
  useEffect(() => {
    if (!loading) {
      sendContext();
    }
  }, [resolvedTheme, i18n.language, loading, sendContext]);

  // Handle messages from iframe (API calls)
  useEffect(() => {
    const handleMessage = async (event: MessageEvent) => {
      // Validate source — only accept messages from our specific iframe window
      // This is more secure than origin checking: works with sandboxed (null-origin) iframes
      // and prevents spoofing from other windows/iframes
      if (event.source !== iframeRef.current?.contentWindow) return;

      const data = event.data;
      if (!data || typeof data !== 'object') return;

      if (data.type === 'langbot:open-resource') {
        // Same-tab navigation requires an interaction in the visible source Page.
        if (
          !workspaceId ||
          loading ||
          document.activeElement !== iframeRef.current ||
          !navigator.userActivation?.isActive
        )
          return;
        const path = pluginResourcePath(data.kind, data.id);
        if (!path) return;
        rememberPluginPage(returnKey, data.returnState);
        navigate(path);
        return;
      }

      if (data.type === 'langbot:page-view') {
        const next = updatePluginPageView(params, data.view);
        if (next) setParams(next);
        return;
      }

      // Validate requestId format to prevent injection
      if (data.type === 'langbot:api') {
        const { requestId, endpoint, method, body } = data;
        if (typeof requestId !== 'string' || typeof endpoint !== 'string')
          return;
        // Sanitize endpoint — must start with / and not contain ..
        if (!endpoint.startsWith('/') || endpoint.includes('..')) return;
        const normalizedMethod =
          typeof method === 'string' ? method.toUpperCase() : 'POST';
        if (
          !['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].includes(normalizedMethod)
        )
          return;
        try {
          const result = await httpClient.pluginPageApi(
            author,
            pluginName,
            pageId,
            endpoint,
            normalizedMethod,
            body,
          );
          iframeRef.current?.contentWindow?.postMessage(
            {
              type: 'langbot:api:response',
              requestId,
              data: result,
            },
            '*',
          );
        } catch (err: unknown) {
          const errorMsg = err instanceof Error ? err.message : String(err);
          iframeRef.current?.contentWindow?.postMessage(
            {
              type: 'langbot:api:response',
              requestId,
              error: errorMsg,
            },
            '*',
          );
        }
      }
    };

    window.addEventListener('message', handleMessage);
    return () => window.removeEventListener('message', handleMessage);
  }, [
    author,
    pluginName,
    pageId,
    params,
    setParams,
    workspaceId,
    loading,
    navigate,
    returnKey,
  ]);

  return (
    <div className="flex flex-col h-full w-full">
      {assetError ? (
        <LoadErrorState
          title={t('plugins.loadFailed')}
          className="flex-1"
          onRetry={() => window.location.reload()}
        />
      ) : loading || !assetUrl ? (
        <EntityLoadState />
      ) : null}
      {!assetError && assetUrl && (
        <iframe
          ref={iframeRef}
          src={assetUrl}
          className="flex-1 w-full border-0 rounded-md"
          style={{ display: loading ? 'none' : 'block' }}
          onLoad={() => {
            setLoadedAssetUrl(assetUrl);
            sendContext();
          }}
          sandbox="allow-scripts allow-forms"
          title={`${author}/${pluginName} - ${pagePath}`}
        />
      )}
    </div>
  );
}
