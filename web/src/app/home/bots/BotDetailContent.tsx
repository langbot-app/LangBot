import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import EntityLoadState from '@/components/EntityLoadState';
import { useState, useEffect, useRef, useCallback } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { Badge } from '@/components/ui/badge';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import BotForm, {
  BotFormHandle,
} from '@/app/home/bots/components/bot-form/BotForm';
import { BotLogListComponent } from '@/app/home/bots/components/bot-log/view/BotLogListComponent';
import BotSessionMonitor from '@/app/home/bots/components/bot-session/BotSessionMonitor';
import WxoaMenuEditor from '@/app/home/bots/components/bot-menu/WxoaMenuEditor';
import { MENU_PUBLISH_ACTION } from '@/app/home/bots/components/bot-menu/wxoa-menu-model';
import type { BotSessionMonitorHandle } from '@/app/home/bots/components/bot-session/BotSessionMonitor';
import { httpClient } from '@/app/infra/http/HttpClient';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { useTranslation } from 'react-i18next';
import {
  Settings,
  FileText,
  Users,
  RefreshCw,
  Trash2,
  Loader2,
  PanelBottom,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { toast } from 'sonner';
import { showBotError } from './bot-error';
import { useCurrentWorkspace } from '@/app/infra/http';
import { Bot } from '@/app/infra/entities/api';
import EntityBasicInfoDialog, {
  EntityBasicInfoValues,
} from '@/app/home/components/entity-basic-info/EntityBasicInfoDialog';
import AdapterEventDebugDialog from './components/bot-form/AdapterEventDebugDialog';
import EntityTitleEditButton from '@/app/home/components/entity-basic-info/EntityTitleEditButton';
import UpgradeChecksBanner from '@/app/home/components/upgrade-checks/UpgradeChecks';
import LineAdapterUpgrade from './components/bot-form/LineAdapterUpgrade';

export default function BotDetailContent({ id }: { id: string }) {
  const isCreateMode = id === 'new';
  const navigate = useNavigate();
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const canManage =
    currentWorkspace?.permissions.includes('resource.manage') ?? false;
  const canViewMonitoring =
    currentWorkspace?.permissions.includes('resource.view') ?? false;
  const { refreshBots, bots, setDetailEntityName } = useSidebarData();

  // Set breadcrumb entity name
  useEffect(() => {
    if (isCreateMode) {
      setDetailEntityName(t('bots.createBot'));
    } else {
      const bot = bots.find((b) => b.id === id);
      setDetailEntityName(bot?.name ?? id);
    }
    return () => setDetailEntityName(null);
  }, [id, isCreateMode, bots, setDetailEntityName, t]);

  const [searchParams, setSearchParams] = useSearchParams();
  const requestedTab = searchParams.get('tab');
  // Adapters that can publish a custom menu (WeChat Official Account) get a menu tab.
  const [supportsMenu, setSupportsMenu] = useState(false);
  const activeTab =
    !isCreateMode &&
    ((canViewMonitoring && ['logs', 'sessions'].includes(requestedTab || '')) ||
      (supportsMenu && requestedTab === 'menu'))
      ? requestedTab!
      : 'config';
  const setActiveTab = (tab: string) =>
    setSearchParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        next.set('tab', tab);
        return next;
      },
      { replace: true },
    );
  const [adapterLabel, setAdapterLabel] = useState('');
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [basicInfoOpen, setBasicInfoOpen] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [bot, setBot] = useState<Bot | null>(null);
  const [isRefreshingSessions, setIsRefreshingSessions] = useState(false);
  const sessionMonitorRef = useRef<BotSessionMonitorHandle>(null);
  const botFormRef = useRef<BotFormHandle>(null);
  const [botFormKey, setBotFormKey] = useState(0);
  const [lineUpgradeRefreshRequired, setLineUpgradeRefreshRequired] =
    useState(false);

  useEffect(() => {
    const adapterName = bot?.adapter;
    if (!adapterName) return;
    let cancelled = false;
    httpClient
      .getAdapter(adapterName)
      .then((res) => {
        if (cancelled) return;
        setSupportsMenu(
          (res.adapter.spec.platform_specific_apis || []).some(
            (item) => item.action === MENU_PUBLISH_ACTION,
          ),
        );
      })
      .catch(() => setSupportsMenu(false));
    return () => {
      cancelled = true;
    };
  }, [bot?.adapter]);

  // Track whether the form has unsaved changes
  const [formDirty, setFormDirty] = useState(false);
  useUnsavedChanges(formDirty);

  // Enable state managed here so the header switch works
  const [botEnabled, setBotEnabled] = useState(true);
  const [isTogglingEnable, setIsTogglingEnable] = useState(false);
  const [enableLoaded, setEnableLoaded] = useState(false);

  const showSavedBot = useCallback((saved: Bot) => {
    setBot(saved);
    setBotEnabled(saved.enable ?? true);
  }, []);

  const refreshBot = useCallback(async () => {
    const { bot } = await httpClient.getBot(id);
    showSavedBot(bot);
    return bot;
  }, [id, showSavedBot]);

  useEffect(() => {
    if (!isCreateMode) {
      setLoadFailed(false);
      refreshBot()
        .then(() => setEnableLoaded(true))
        .catch(() => setLoadFailed(true));
    }
  }, [isCreateMode, loadAttempt, refreshBot]);

  const handleEnableToggle = useCallback(
    async (checked: boolean) => {
      if (isTogglingEnable) return;
      const prev = botEnabled;
      setIsTogglingEnable(true);
      setBotEnabled(checked);
      try {
        await httpClient.updateBot(id, { enable: checked });
        setBot((current) =>
          current ? { ...current, enable: checked } : current,
        );
        if (bot?.adapter === 'LINE') {
          const saved = await refreshBot().catch(() => null);
          if (saved)
            botFormRef.current?.syncSavedBot(saved, { enable: checked });
        }
        toast.success(
          t(checked ? 'bots.enableConfirmed' : 'bots.disableConfirmed'),
        );
        refreshBots();
      } catch (error) {
        setBotEnabled(prev);
        showBotError(error, t('bots.setBotEnableError'), t);
      } finally {
        setIsTogglingEnable(false);
      }
    },
    [
      id,
      bot?.adapter,
      botEnabled,
      isTogglingEnable,
      refreshBot,
      refreshBots,
      t,
    ],
  );

  function handleFormSubmit(saved?: Bot) {
    if (saved) showSavedBot(saved);
    else void refreshBot().catch(() => {});
    refreshBots();
  }

  async function refreshBotAfterLineRollback() {
    try {
      const { bot: saved } = await httpClient.getBot(id);
      const changed = botFormRef.current?.syncSavedBot(saved);
      if (typeof changed === 'boolean') {
        showSavedBot(saved);
        setLineUpgradeRefreshRequired(false);
        return changed;
      }
    } catch {
      // Keep the current saved snapshot until the detail and form can both refresh.
    }
    setLineUpgradeRefreshRequired(true);
    return false;
  }

  function handleLineUpgraded(adapter: 'line-omni', enabled: boolean) {
    setBot((current) =>
      current ? { ...current, adapter, enable: enabled } : current,
    );
    setBotEnabled(enabled);
    setBotFormKey((key) => key + 1);
    refreshBots();
  }

  function handleBotDeleted() {
    refreshBots();
    navigate('/home/bots');
  }

  function handleNewBotCreated(newBotId: string) {
    refreshBots();
    navigate(`/home/bots?id=${encodeURIComponent(newBotId)}`);
  }

  async function saveBasicInfo(values: EntityBasicInfoValues) {
    try {
      await httpClient.updateBot(id, {
        name: values.name,
        description: values.description,
      });
      setBot((current) => (current ? { ...current, ...values } : current));
      botFormRef.current?.syncBasicInfo(values);
      if (bot?.adapter === 'LINE') {
        const saved = await refreshBot().catch(() => null);
        if (saved) botFormRef.current?.syncSavedBot(saved, values);
      }
      await refreshBots();
      toast.success(t('bots.saveSuccess'));
    } catch (error) {
      showBotError(error, t('bots.saveError'), t);
      throw error;
    }
  }

  function confirmDelete() {
    httpClient
      .deleteBot(id)
      .then(() => {
        setShowDeleteConfirm(false);
        toast.success(t('bots.deleteSuccess'));
        handleBotDeleted();
      })
      .catch((err) => {
        toast.error(t('bots.deleteError') + err.msg);
      });
  }

  // ==================== Create Mode ====================
  if (isCreateMode) {
    return (
      <div className="flex h-full min-w-0 flex-col">
        {/* Header */}
        <div className="flex items-center justify-between pb-4 shrink-0">
          <h1 className="text-xl font-semibold">{t('bots.createBot')}</h1>
          {canManage && adapterLabel && (
            <Button type="submit" form="bot-form" data-guide="bot-submit">
              {t('common.submit')}
            </Button>
          )}
        </div>

        {/* Content */}
        <div className="min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden">
          <div className="mx-auto w-full min-w-0 max-w-7xl pb-8">
            <fieldset className="contents" disabled={!canManage}>
              <BotForm
                initBotId={undefined}
                onFormSubmit={handleFormSubmit}
                onNewBotCreated={handleNewBotCreated}
                guideEnabled={canManage}
                onAdapterLabelChange={setAdapterLabel}
              />
            </fieldset>
          </div>
        </div>
      </div>
    );
  }

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!enableLoaded) return <EntityLoadState />;

  // ==================== Edit Mode ====================
  return (
    <>
      <div className="flex h-full min-w-0 flex-col">
        {/* Sticky Header: title + enable switch + save button */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 pb-4">
          <div className="flex min-w-0 items-center gap-4">
            <div className="flex min-w-0 items-center gap-1">
              <h1 className="truncate text-xl font-semibold">
                {bot?.name || t('bots.editBot')}
              </h1>
              {canManage && (
                <EntityTitleEditButton onClick={() => setBasicInfoOpen(true)} />
              )}
            </div>
            {enableLoaded && (
              <div className="flex items-center gap-2">
                <Badge
                  status={
                    isTogglingEnable
                      ? 'pending'
                      : botEnabled
                        ? 'enabled'
                        : 'disabled'
                  }
                  className="gap-1.5 rounded-full"
                  role="status"
                  aria-live="polite"
                >
                  {isTogglingEnable ? (
                    <Loader2 className="animate-spin" aria-hidden="true" />
                  ) : (
                    <span
                      className="size-1.5 rounded-full bg-current"
                      aria-hidden="true"
                    />
                  )}
                  {t(
                    isTogglingEnable
                      ? botEnabled
                        ? 'bots.enabling'
                        : 'bots.disabling'
                      : botEnabled
                        ? 'bots.enableConfirmed'
                        : 'bots.disableConfirmed',
                  )}
                </Badge>
                <Switch
                  id="bot-enable-switch"
                  checked={botEnabled}
                  onCheckedChange={handleEnableToggle}
                  disabled={!canManage || isTogglingEnable}
                  aria-label={t('common.enable')}
                  aria-busy={isTogglingEnable}
                />
              </div>
            )}
          </div>
          {canManage && (
            <div className="flex max-w-full flex-wrap items-center gap-2">
              {activeTab === 'config' && (
                <AdapterEventDebugDialog
                  key={id}
                  botId={id}
                  adapterLabel={adapterLabel}
                />
              )}
              {activeTab === 'config' && bot?.adapter === 'LINE' && (
                <LineAdapterUpgrade
                  botId={id}
                  updatedAt={bot.updated_at}
                  getSavedLineRevision={() =>
                    botFormRef.current?.getSavedLineRevision()
                  }
                  formDirty={formDirty}
                  disabled={isTogglingEnable}
                  refreshRequired={lineUpgradeRefreshRequired}
                  onRefreshAfterRollback={refreshBotAfterLineRollback}
                  onUpgraded={handleLineUpgraded}
                />
              )}
              <Button
                type="submit"
                form="bot-form"
                disabled={!enableLoaded || !formDirty || isTogglingEnable}
                className={activeTab !== 'config' ? 'invisible' : ''}
                data-guide="bot-config-save"
              >
                {t(
                  formDirty && !botEnabled
                    ? 'bots.saveAndEnable'
                    : 'common.save',
                )}
              </Button>
              <Button
                type="button"
                variant="destructive"
                onClick={() => setShowDeleteConfirm(true)}
              >
                <Trash2 className="size-4" />
                {t('common.delete')}
              </Button>
            </div>
          )}
        </div>

        <div className="shrink-0 empty:hidden [&:has(>*)]:pb-3">
          <UpgradeChecksBanner />
        </div>

        {/* Horizontal Tabs */}
        <Tabs
          key={id}
          value={activeTab}
          onValueChange={setActiveTab}
          className="flex min-h-0 min-w-0 flex-1 flex-col"
        >
          <div className="flex shrink-0 items-center gap-1">
            <TabsList>
              <TabsTrigger value="config" className="gap-1.5">
                <Settings className="size-3.5" />
                {t('bots.configuration')}
              </TabsTrigger>
              {supportsMenu && (
                <TabsTrigger value="menu" className="gap-1.5">
                  <PanelBottom className="size-3.5" />
                  {t('wxoaMenu.tab')}
                </TabsTrigger>
              )}
              {canViewMonitoring && (
                <TabsTrigger value="logs" className="gap-1.5">
                  <FileText className="size-3.5" />
                  {t('bots.logs')}
                </TabsTrigger>
              )}
              {canViewMonitoring && (
                <TabsTrigger value="sessions" className="gap-1.5">
                  <Users className="size-3.5" />
                  {t('bots.sessionMonitor.title')}
                </TabsTrigger>
              )}
            </TabsList>
            {activeTab === 'sessions' && (
              <button
                type="button"
                aria-label={t('bots.sessionMonitor.refresh')}
                title={t('bots.sessionMonitor.refresh')}
                className="inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:pointer-events-none disabled:opacity-50"
                disabled={isRefreshingSessions}
                onClick={() => {
                  if (isRefreshingSessions) return;
                  setIsRefreshingSessions(true);
                  const minDelay = new Promise((r) => setTimeout(r, 500));
                  Promise.all([
                    sessionMonitorRef.current?.refreshSessions(),
                    minDelay,
                  ]).finally(() => setIsRefreshingSessions(false));
                }}
              >
                <RefreshCw
                  className={cn(
                    'size-3.5',
                    isRefreshingSessions && 'animate-spin',
                  )}
                />
              </button>
            )}
          </div>

          {/* Tab: Configuration */}
          <TabsContent
            value="config"
            className="mt-4 min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden lg:overflow-hidden"
          >
            <div className="min-h-0 min-w-0 pb-4 lg:h-full lg:pb-0">
              <fieldset className="contents" disabled={!canManage}>
                <BotForm
                  key={botFormKey}
                  ref={botFormRef}
                  initBotId={id}
                  onFormSubmit={handleFormSubmit}
                  onNewBotCreated={handleNewBotCreated}
                  onDirtyChange={setFormDirty}
                  onAdapterLabelChange={setAdapterLabel}
                  guideEnabled={canManage}
                />
              </fieldset>
            </div>
          </TabsContent>

          {/* Tab: Custom menu */}
          {supportsMenu && (
            <TabsContent
              value="menu"
              className="mt-4 min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden"
            >
              <WxoaMenuEditor
                botId={id}
                botName={bot?.name || ''}
                enabled={botEnabled}
                canManage={canManage}
              />
            </TabsContent>
          )}

          {/* Tab: Logs */}
          {canViewMonitoring && (
            <TabsContent
              value="logs"
              className="flex-1 min-h-0 overflow-y-auto mt-4"
            >
              <BotLogListComponent botId={id} />
            </TabsContent>
          )}

          {/* Tab: Sessions */}
          {canViewMonitoring && (
            <TabsContent value="sessions" className="flex-1 min-h-0 mt-4">
              <BotSessionMonitor ref={sessionMonitorRef} botId={id} />
            </TabsContent>
          )}
        </Tabs>
      </div>

      {/* Delete confirmation dialog */}
      <Dialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('common.confirmDelete')}</DialogTitle>
            <DialogDescription className="sr-only">
              {t('bots.deleteConfirmation')}
            </DialogDescription>
          </DialogHeader>
          <div className="py-4">{t('bots.deleteConfirmation')}</div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowDeleteConfirm(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button variant="destructive" onClick={confirmDelete}>
              {t('common.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <EntityBasicInfoDialog
        open={basicInfoOpen}
        onOpenChange={setBasicInfoOpen}
        values={{
          name: bot?.name || '',
          description: bot?.description || '',
        }}
        showEmoji={false}
        onSave={saveBasicInfo}
      />
    </>
  );
}
