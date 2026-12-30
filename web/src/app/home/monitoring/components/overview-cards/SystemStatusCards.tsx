import React, { useEffect, useState, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Plug,
  Box,
  CircleCheck,
  CircleX,
  Info,
  Container,
  Clock,
  Cpu,
  HardDrive,
  Network,
  Image,
  FolderOpen,
} from 'lucide-react';
import { Card } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  ApiRespPluginSystemStatus,
  ApiRespBoxStatus,
  BoxSessionInfo,
} from '@/app/infra/entities/api';
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { backendClient } from '@/app/infra/http';

import { uiLocale } from '@/i18n/locale';
type StatusState = 'ok' | 'disabled' | 'failed' | null;

function StatusDot({ state }: { state: StatusState }) {
  if (state === null)
    return <span className="w-2 h-2 rounded-full bg-muted-foreground/40" />;
  if (state === 'ok')
    return <span className="w-2 h-2 rounded-full bg-green-500" />;
  if (state === 'disabled')
    return <span className="w-2 h-2 rounded-full bg-muted-foreground/60" />;
  return <span className="w-2 h-2 rounded-full bg-red-500" />;
}

interface SystemStatusCardProps {
  refreshKey?: number;
}

export default function SystemStatusCard({
  refreshKey,
}: SystemStatusCardProps) {
  const { t } = useTranslation();
  const [pluginStatus, setPluginStatus] =
    useState<ApiRespPluginSystemStatus | null>(null);
  const [boxStatus, setBoxStatus] = useState<ApiRespBoxStatus | null>(null);
  const [boxSessions, setBoxSessions] = useState<BoxSessionInfo[]>([]);
  const [loading, setLoading] = useState(true);
  const [dialogOpen, setDialogOpen] = useState(false);

  const fetchStatus = useCallback(async () => {
    try {
      const [plugin, box] = await Promise.all([
        backendClient.getPluginSystemStatus().catch(() => null),
        backendClient.getBoxRuntimeStatus().catch(() => null),
      ]);
      // Sessions only exist on a reachable Box; skip the request otherwise
      // instead of polling an endpoint that can only fail.
      const sessions =
        box?.hidden || !box?.available
          ? []
          : await backendClient
              .getBoxSessions()
              .catch(() => [] as BoxSessionInfo[]);
      setPluginStatus(plugin);
      setBoxStatus(box);
      setBoxSessions(Array.isArray(sessions) ? sessions : []);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchStatus();
    const interval = setInterval(fetchStatus, 30_000);
    return () => clearInterval(interval);
  }, [fetchStatus, refreshKey]);

  const pluginOk = pluginStatus
    ? pluginStatus.is_enable && pluginStatus.is_connected
    : null;
  const pluginState: StatusState = pluginStatus
    ? pluginStatus.is_enable && pluginStatus.is_connected
      ? 'ok'
      : !pluginStatus.is_enable
        ? 'disabled'
        : 'failed'
    : null;
  const boxOk = boxStatus ? boxStatus.available : null;
  const hideBoxRuntime = boxStatus?.hidden === true;
  // Box has three observable states: connected (ok), disabled by config
  // (enabled = false → distinct gray dot + "disabled" hint), and configured
  // but failed (red dot + connector_error). The dashboard must distinguish
  // them so operators can tell intentional-off from misconfigured.
  const boxState: StatusState = boxStatus
    ? boxStatus.available
      ? 'ok'
      : boxStatus.enabled === false
        ? 'disabled'
        : 'failed'
    : null;

  const handleOpenDialog = (e: React.MouseEvent) => {
    e.stopPropagation();
    fetchStatus();
    setDialogOpen(true);
  };

  const status = (state: StatusState) =>
    state === null
      ? '—'
      : t(
          state === 'ok'
            ? 'monitoring.connected'
            : state === 'disabled'
              ? 'monitoring.disabled'
              : 'monitoring.disconnected',
        );
  return (
    <>
      <Card
        aria-busy={loading}
        className="min-w-0 gap-2 p-4 @4xl/monitoring:mx-4 @4xl/monitoring:rounded-none bg-muted/60 @4xl/monitoring:bg-transparent @4xl/monitoring:px-0 @4xl/monitoring:pt-3"
      >
        <div className="flex items-center justify-between gap-3">
          <h2 className="font-semibold">{t('monitoring.systemStatus')}</h2>
          <Button
            variant="ghost"
            size="icon"
            aria-label={t('monitoring.systemStatus')}
            className="size-7 text-muted-foreground"
            onClick={handleOpenDialog}
          >
            <Info className="size-4" />
          </Button>
        </div>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
          <Plug className="size-4 text-muted-foreground" />
          <span>{t('monitoring.pluginRuntime')}</span>
          <span className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground">
            <StatusDot state={pluginState} />
            {status(pluginState)}
          </span>
        </div>
        {!hideBoxRuntime && (
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
            <Box className="size-4 text-muted-foreground" />
            <span>{t('monitoring.boxRuntime')}</span>
            <span className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground">
              <StatusDot state={boxState} />
              {status(boxState)}
            </span>
          </div>
        )}
      </Card>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-h-[85dvh] overflow-hidden flex flex-col max-sm:p-4 sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>{t('monitoring.systemStatus')}</DialogTitle>
          </DialogHeader>

          <TooltipProvider>
            <div className="space-y-5 overflow-y-auto flex-1 pr-1">
              {/* Plugin Runtime */}
              <div className="space-y-2">
                <div className="flex items-center gap-2">
                  <Plug className="w-4 h-4 text-muted-foreground" />
                  <span className="text-sm font-semibold">
                    {t('monitoring.pluginRuntime')}
                  </span>
                </div>
                <div className="ml-6 text-sm space-y-1">
                  <div className="flex items-center gap-1.5">
                    {pluginOk ? (
                      <CircleCheck className="w-4 h-4 text-green-600" />
                    ) : (
                      <CircleX className="w-4 h-4 text-red-500" />
                    )}
                    <span
                      className={
                        pluginOk
                          ? 'text-green-600 font-medium'
                          : 'text-red-500 font-medium'
                      }
                    >
                      {pluginOk
                        ? t('monitoring.connected')
                        : pluginStatus && !pluginStatus.is_enable
                          ? t('monitoring.disabled')
                          : t('monitoring.disconnected')}
                    </span>
                  </div>
                  {pluginStatus && !pluginStatus.is_enable && (
                    <p className="text-muted-foreground text-xs">
                      {t('monitoring.pluginDisabled')}
                    </p>
                  )}
                  {pluginStatus &&
                    !pluginOk &&
                    pluginStatus.is_enable &&
                    pluginStatus.plugin_connector_error &&
                    pluginStatus.plugin_connector_error !== 'ok' && (
                      <p className="text-red-400 text-xs break-all">
                        {pluginStatus.plugin_connector_error}
                      </p>
                    )}
                </div>
              </div>

              {!hideBoxRuntime && (
                <>
                  {/* Box Runtime */}
                  <div className="space-y-2">
                    <div className="flex items-center gap-2">
                      <Box className="w-4 h-4 text-muted-foreground" />
                      <span className="text-sm font-semibold">
                        {t('monitoring.boxRuntime')}
                      </span>
                    </div>
                    <div className="ml-6 text-sm space-y-1">
                      <div className="flex items-center gap-1.5">
                        {boxState === 'ok' ? (
                          <CircleCheck className="w-4 h-4 text-green-600" />
                        ) : (
                          <CircleX
                            className={
                              boxState === 'disabled'
                                ? 'w-4 h-4 text-muted-foreground'
                                : 'w-4 h-4 text-red-500'
                            }
                          />
                        )}
                        <span
                          className={
                            boxState === 'ok'
                              ? 'text-green-600 font-medium'
                              : boxState === 'disabled'
                                ? 'text-muted-foreground font-medium'
                                : 'text-red-500 font-medium'
                          }
                        >
                          {boxState === 'ok'
                            ? t('monitoring.connected')
                            : boxState === 'disabled'
                              ? t('monitoring.disabled')
                              : t('monitoring.disconnected')}
                        </span>
                      </div>
                      {boxState === 'disabled' && (
                        <p className="text-muted-foreground text-xs">
                          {t('monitoring.boxDisabled')}
                        </p>
                      )}
                      {boxState === 'failed' && boxStatus?.connector_error && (
                        <p className="text-red-400 text-xs break-all">
                          {boxStatus.connector_error}
                        </p>
                      )}
                      {boxStatus && (
                        <div className="text-muted-foreground text-xs space-y-0.5">
                          {boxStatus.backend && (
                            <p>
                              {t('monitoring.boxBackend')}:{' '}
                              <span className="text-foreground font-mono">
                                {boxStatus.backend.name}
                              </span>
                            </p>
                          )}
                          {boxStatus.profile && (
                            <p>
                              {t('monitoring.boxProfile')}:{' '}
                              <span className="text-foreground font-mono">
                                {boxStatus.profile}
                              </span>
                            </p>
                          )}
                          {boxOk && boxStatus.active_sessions !== undefined && (
                            <p>
                              {t('monitoring.boxSandboxes')}:{' '}
                              <span className="text-foreground font-mono">
                                {boxStatus.active_sessions}
                              </span>
                            </p>
                          )}
                        </div>
                      )}

                      {/* Active Sandboxes */}
                      {boxSessions.length > 0 && (
                        <div className="mt-3 space-y-2">
                          {boxSessions.map((session) => (
                            <div
                              key={session.session_id}
                              className="rounded-xl bg-muted/60 p-3 space-y-2"
                            >
                              <div className="flex items-center gap-1.5 min-w-0">
                                <Container className="w-4 h-4 text-muted-foreground flex-shrink-0" />
                                <Tooltip>
                                  <TooltipTrigger asChild>
                                    <span className="font-mono font-semibold text-foreground truncate text-sm">
                                      {session.session_id}
                                    </span>
                                  </TooltipTrigger>
                                  <TooltipContent>
                                    {session.session_id}
                                  </TooltipContent>
                                </Tooltip>
                              </div>
                              <div className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs">
                                <div className="flex items-center gap-1.5 text-muted-foreground min-w-0">
                                  <Image className="w-3 h-3 flex-shrink-0" />
                                  <Tooltip>
                                    <TooltipTrigger asChild>
                                      <span className="text-foreground font-mono truncate">
                                        {session.image}
                                      </span>
                                    </TooltipTrigger>
                                    <TooltipContent>
                                      {session.image}
                                    </TooltipContent>
                                  </Tooltip>
                                </div>
                                <div className="flex items-center gap-1.5 text-muted-foreground">
                                  <HardDrive className="w-3 h-3 flex-shrink-0" />
                                  <span className="text-foreground">
                                    {session.backend_name}
                                  </span>
                                </div>
                                <div className="flex items-center gap-1.5 text-muted-foreground">
                                  <Cpu className="w-3 h-3 flex-shrink-0" />
                                  <span className="text-foreground">
                                    {session.cpus} CPU / {session.memory_mb} MB
                                  </span>
                                </div>
                                <div className="flex items-center gap-1.5 text-muted-foreground">
                                  <Network className="w-3 h-3 flex-shrink-0" />
                                  <span className="text-foreground">
                                    {session.network}
                                  </span>
                                </div>
                                {session.host_path && (
                                  <div className="flex items-center gap-1.5 text-muted-foreground col-span-2 min-w-0">
                                    <FolderOpen className="w-3 h-3 flex-shrink-0" />
                                    <Tooltip>
                                      <TooltipTrigger asChild>
                                        <span className="text-foreground font-mono truncate">
                                          {session.host_path} :{' '}
                                          {session.mount_path}{' '}
                                          <span className="text-muted-foreground">
                                            ({session.host_path_mode})
                                          </span>
                                        </span>
                                      </TooltipTrigger>
                                      <TooltipContent>
                                        {session.host_path} :{' '}
                                        {session.mount_path} (
                                        {session.host_path_mode})
                                      </TooltipContent>
                                    </Tooltip>
                                  </div>
                                )}
                                <div className="flex items-center gap-1.5 text-muted-foreground">
                                  <Clock className="w-3 h-3 flex-shrink-0" />
                                  <span>
                                    {t('monitoring.boxSessionCreated')}:{' '}
                                    <span className="text-foreground">
                                      {new Date(
                                        session.created_at,
                                      ).toLocaleString(uiLocale())}
                                    </span>
                                  </span>
                                </div>
                                <div className="flex items-center gap-1.5 text-muted-foreground">
                                  <Clock className="w-3 h-3 flex-shrink-0" />
                                  <span>
                                    {t('monitoring.boxSessionLastUsed')}:{' '}
                                    <span className="text-foreground">
                                      {new Date(
                                        session.last_used_at,
                                      ).toLocaleString(uiLocale())}
                                    </span>
                                  </span>
                                </div>
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>
                </>
              )}
            </div>
          </TooltipProvider>
        </DialogContent>
      </Dialog>
    </>
  );
}
