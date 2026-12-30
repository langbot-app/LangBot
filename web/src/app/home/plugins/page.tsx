import PluginInstalledComponent, {
  PluginInstalledComponentRef,
} from '@/app/home/plugins/components/plugin-installed/PluginInstalledComponent';
import PluginDetailContent from './PluginDetailContent';
import { useCurrentWorkspace } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import {
  Power,
  Code,
  Copy,
  Check,
  Bug,
  Unlink,
  Search,
  X,
  Plus,
} from 'lucide-react';
import { copyToClipboard } from '@/app/utils/clipboard';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Alert, AlertTitle, AlertDescription } from '@/components/ui/alert';
import LoadErrorState from '@/components/LoadErrorState';
import { Skeleton } from '@/components/ui/skeleton';
import { Input } from '@/components/ui/input';
import React, { useState, useRef, useEffect } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { httpClient } from '@/app/infra/http/HttpClient';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import { ApiRespPluginSystemStatus } from '@/app/infra/entities/api';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import {
  PluginInstallTaskQueue,
  usePluginInstallTasks,
} from '@/app/home/plugins/components/plugin-install-task';
import { uiLocale } from '@/i18n/locale';
export default function PluginConfigPage() {
  const [searchParams] = useSearchParams();
  const detailId = searchParams.get('id');

  if (detailId) {
    return <PluginDetailContent key={detailId} id={detailId} />;
  }

  return <PluginListView />;
}

function PluginListView() {
  const { t } = useTranslation();
  const { refreshPlugins } = useSidebarData();
  const canAdd = useCurrentWorkspace()?.permissions.includes('resource.manage');
  const { selectedTask, registerOnTaskComplete, unregisterOnTaskComplete } =
    usePluginInstallTasks();
  const [pluginSystemStatus, setPluginSystemStatus] =
    useState<ApiRespPluginSystemStatus | null>(null);
  const [statusLoading, setStatusLoading] = useState(true);
  const [statusError, setStatusError] = useState(false);
  const [statusRevision, setStatusRevision] = useState(0);
  const [debugInfo, setDebugInfo] = useState<{
    debug_url: string;
    plugin_debug_key: string;
    expires_at: string;
  } | null>(null);
  const [debugPopoverOpen, setDebugPopoverOpen] = useState(false);
  const [copiedDebugUrl, setCopiedDebugUrl] = useState(false);
  const [copiedDebugKey, setCopiedDebugKey] = useState(false);
  const [installedSearchQuery, setInstalledSearchQuery] = useState('');
  const pluginInstalledRef = useRef<PluginInstalledComponentRef>(null);

  useEffect(() => {
    const fetchPluginSystemStatus = async () => {
      try {
        setStatusLoading(true);
        setStatusError(false);
        const status = await httpClient.getPluginSystemStatus();
        setPluginSystemStatus(status);
      } catch (error) {
        console.error('Failed to fetch plugin system status:', error);
        setStatusError(true);
        toast.error(t('plugins.failedToGetStatus'));
      } finally {
        setStatusLoading(false);
      }
    };

    void fetchPluginSystemStatus();
  }, [t, statusRevision]);

  useEffect(() => {
    const onComplete = (
      taskId: number,
      success: boolean,
      error?: string,
      operation?: 'install' | 'upgrade' | 'restore',
    ) => {
      if (success) {
        if (selectedTask?.taskId !== taskId)
          toast.success(
            operation === 'upgrade'
              ? t('plugins.updateSuccess')
              : operation === 'restore'
                ? t('pluginTombstone.restoreSuccess')
                : t('plugins.installSuccess'),
          );
        pluginInstalledRef.current?.refreshPluginList();
        refreshPlugins();
      } else if (selectedTask?.taskId !== taskId) {
        toast.error(
          error ||
            (operation === 'restore'
              ? t('pluginTombstone.restoreFailed')
              : t('plugins.installFailed')),
        );
      }
    };
    registerOnTaskComplete(onComplete);
    return () => {
      unregisterOnTaskComplete(onComplete);
    };
  }, [
    registerOnTaskComplete,
    unregisterOnTaskComplete,
    refreshPlugins,
    selectedTask?.taskId,
    t,
  ]);

  const handleShowDebugInfo = async () => {
    try {
      const info = await httpClient.getPluginDebugInfo();
      setDebugInfo(info);
      setDebugPopoverOpen(true);
    } catch (error) {
      console.error('Failed to fetch debug info:', error);
      toast.error(t('plugins.failedToGetDebugInfo'));
    }
  };

  const handleCopyDebugInfo = (text: string, type: 'url' | 'key') => {
    copyToClipboard(text).catch(() => {});
    if (type === 'url') {
      setCopiedDebugUrl(true);
      setTimeout(() => setCopiedDebugUrl(false), 2000);
    } else {
      setCopiedDebugKey(true);
      setTimeout(() => setCopiedDebugKey(false), 2000);
    }
  };

  const renderPluginDisabledState = () => (
    <div className="flex justify-center pt-[10vh] px-4">
      <Alert className="max-w-md">
        <Power />
        <AlertTitle>{t('plugins.systemDisabled')}</AlertTitle>
        <AlertDescription>{t('plugins.systemDisabledDesc')}</AlertDescription>
      </Alert>
    </div>
  );

  const renderPluginConnectionErrorState = () => (
    <LoadErrorState
      className="pt-[10vh]"
      icon={<Unlink className="size-5" aria-hidden="true" />}
      title={t('plugins.connectionError')}
      description={t('plugins.connectionErrorDesc')}
      onRetry={() => setStatusRevision((value) => value + 1)}
    />
  );

  const renderLoadingState = () => (
    <div className="flex flex-col gap-3 pt-[10vh] px-4 max-w-md mx-auto">
      <Skeleton className="h-6 w-1/2" />
      <Skeleton className="h-4 w-full" />
      <Skeleton className="h-4 w-5/6" />
    </div>
  );

  if (statusLoading) {
    return renderLoadingState();
  }

  if (statusError) {
    return (
      <LoadErrorState
        title={t('plugins.failedToGetStatus')}
        onRetry={() => setStatusRevision((value) => value + 1)}
      />
    );
  }

  if (!pluginSystemStatus?.is_enable) {
    return renderPluginDisabledState();
  }

  if (!pluginSystemStatus?.is_connected) {
    return renderPluginConnectionErrorState();
  }

  return (
    <div className="@container mx-auto flex h-full w-full min-w-0 max-w-[1104px] flex-col">
      <header className="flex flex-wrap items-center justify-between gap-2 px-1 pb-4 pt-3 @lg:px-5 @lg:pt-6">
        <h1 className="text-[26px] font-semibold tracking-tight @lg:text-[30px]">
          {t('plugins.installed')}
        </h1>
        {canAdd && (
          <Button asChild>
            <Link to="/home/add-extension">
              <Plus />
              {t('sidebar.addExtension')}
            </Link>
          </Button>
        )}
      </header>
      <div className="flex items-center gap-2 px-1 pb-3 @lg:px-5">
        <div className="relative min-w-0 flex-1">
          <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={installedSearchQuery}
            onChange={(e) => setInstalledSearchQuery(e.target.value)}
            placeholder={t('common.search')}
            aria-label={t('plugins.searchInstalled')}
            className="pl-9 pr-8 text-sm"
          />
          {installedSearchQuery && (
            <button
              type="button"
              aria-label={t('common.clear')}
              onClick={() => setInstalledSearchQuery('')}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
        <PluginInstallTaskQueue />

        {canAdd && (
          <Popover open={debugPopoverOpen} onOpenChange={setDebugPopoverOpen}>
            <PopoverTrigger asChild>
              <Button
                variant="outline"
                className="size-10 has-[>svg]:px-0 @[52rem]:w-auto @[52rem]:has-[>svg]:px-3"
                aria-label={t('plugins.debugInfo')}
                title={t('plugins.debugInfo')}
                onClick={handleShowDebugInfo}
              >
                <Code className="size-4" />
                <span className="hidden @[52rem]:inline">
                  {t('plugins.debugInfo')}
                </span>
              </Button>
            </PopoverTrigger>
            <PopoverContent
              className="w-[calc(100vw-2rem)] max-w-[380px]"
              align="end"
            >
              <div className="space-y-3">
                <div className="flex items-center gap-2 pb-1">
                  <Bug className="w-4 h-4" />
                  <h4 className="font-semibold text-sm">
                    {t('plugins.debugInfoTitle')}
                  </h4>
                </div>

                <div className="flex items-center gap-2">
                  <label className="text-sm font-medium whitespace-nowrap min-w-[50px]">
                    {t('plugins.debugUrl')}:
                  </label>
                  <Input
                    value={debugInfo?.debug_url || ''}
                    readOnly
                    aria-label={t('plugins.debugUrl')}
                    className="flex-1 min-w-0 font-mono text-xs h-8"
                  />
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-8 w-8 shrink-0"
                    onClick={() =>
                      handleCopyDebugInfo(debugInfo?.debug_url || '', 'url')
                    }
                  >
                    {copiedDebugUrl ? (
                      <Check className="w-3.5 h-3.5 text-green-600" />
                    ) : (
                      <Copy className="w-3.5 h-3.5" />
                    )}
                  </Button>
                </div>

                <div className="space-y-1">
                  <div className="flex items-center gap-2">
                    <label className="text-sm font-medium whitespace-nowrap min-w-[50px]">
                      {t('plugins.debugKey')}:
                    </label>
                    <Input
                      value={
                        debugInfo?.plugin_debug_key || t('plugins.noDebugKey')
                      }
                      readOnly
                      aria-label={t('plugins.debugKey')}
                      className="min-w-0 flex-1 font-mono text-xs h-8"
                    />
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-8 w-8 shrink-0"
                      onClick={() =>
                        handleCopyDebugInfo(
                          debugInfo?.plugin_debug_key || '',
                          'key',
                        )
                      }
                      disabled={!debugInfo?.plugin_debug_key}
                    >
                      {copiedDebugKey ? (
                        <Check className="w-3.5 h-3.5 text-green-600" />
                      ) : (
                        <Copy className="w-3.5 h-3.5" />
                      )}
                    </Button>
                  </div>
                  {debugInfo?.expires_at && (
                    <p className="text-xs text-muted-foreground pl-[58px]">
                      {t('plugins.debugKeyExpires', {
                        time: new Date(debugInfo.expires_at).toLocaleString(
                          uiLocale(),
                        ),
                      })}
                    </p>
                  )}
                  {!debugInfo?.plugin_debug_key && (
                    <p className="text-xs text-muted-foreground ml-[58px]">
                      {t('plugins.debugKeyDisabled')}
                    </p>
                  )}
                </div>
              </div>
            </PopoverContent>
          </Popover>
        )}
      </div>
      <PluginInstalledComponent
        ref={pluginInstalledRef}
        searchQuery={installedSearchQuery}
        onClearSearch={() => setInstalledSearchQuery('')}
      />
    </div>
  );
}
