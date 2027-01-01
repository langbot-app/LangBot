import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import EntityLoadState from '@/components/EntityLoadState';
import { useState, useEffect, useRef, useCallback } from 'react';
import { useBlocker, useNavigate, useSearchParams } from 'react-router-dom';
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
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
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
import { Bot } from '@/app/infra/entities/api';
import EntityBasicInfoDialog, {
  EntityBasicInfoValues,
} from '@/app/home/components/entity-basic-info/EntityBasicInfoDialog';
import AdapterEventDebugDialog from './components/bot-form/AdapterEventDebugDialog';
import EntityTitleEditButton from '@/app/home/components/entity-basic-info/EntityTitleEditButton';
import UpgradeChecksBanner from '@/app/home/components/upgrade-checks/UpgradeChecks';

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

  useEffect(() => {
    const adapterName = bot?.adapter;
    if (!adapterName) return;
    let cancelled = false;
    backendClient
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
  const [formSaving, setFormSaving] = useState(false);
  useUnsavedChanges(formDirty);
  const leavingCreatePage = useRef(false);
  const leave = useBlocker(
    ({ currentLocation, nextLocation }) =>
      isCreateMode &&
      (formDirty || formSaving) &&
      !leavingCreatePage.current &&
      (currentLocation.pathname !== nextLocation.pathname ||
        new URLSearchParams(nextLocation.search).get('id') !== id),
  );

  // Enable state managed here so the header switch works
  const [botEnabled, setBotEnabled] = useState(true);
  const [isTogglingEnable, setIsTogglingEnable] = useState(false);
  const [enableLoaded, setEnableLoaded] = useState(false);

  // Fetch bot enable state
  useEffect(() => {
    if (!isCreateMode) {
      setLoadFailed(false);
      backendClient
        .getBot(id)
        .then((res) => {
          setBot(res.bot);
          setBotEnabled(res.bot.enable ?? true);
          setEnableLoaded(true);
        })
        .catch(() => setLoadFailed(true));
    }
  }, [id, isCreateMode, loadAttempt]);

  const handleEnableToggle = useCallback(
    async (checked: boolean) => {
      if (isTogglingEnable) return;
      const prev = botEnabled;
      setIsTogglingEnable(true);
      setBotEnabled(checked);
      try {
        const result = await backendClient.updateBot(
          id,
          { enable: checked },
          bot?.config_revision,
        );
        botFormRef.current?.advanceRevision(
          bot?.config_revision,
          result?.revision,
        );
        setBot((current) =>
          current
            ? {
                ...current,
                enable: checked,
                config_revision: result?.revision ?? current.config_revision,
              }
            : current,
        );
        toast.success(
          t(checked ? 'bots.enableConfirmed' : 'bots.disableConfirmed'),
        );
        refreshBots();
      } catch (error) {
        setBotEnabled(prev);
        if ((error as { code?: string })?.code === 'config_conflict')
          toast.error(t('common.settingsChanged'));
        else showBotError(error, t('bots.setBotEnableError'), t);
      } finally {
        setIsTogglingEnable(false);
      }
    },
    [id, bot?.config_revision, botEnabled, isTogglingEnable, refreshBots, t],
  );

  function handleFormSubmit() {
    // Re-sync enable state after form save (form may update enable too)
    backendClient.getBot(id).then((res) => {
      setBot(res.bot);
      setBotEnabled(res.bot.enable ?? true);
    });
    refreshBots();
  }

  function handleBotDeleted() {
    refreshBots();
    navigate('/home/bots');
  }

  function handleNewBotCreated(newBotId: string) {
    refreshBots();
    if (leavingCreatePage.current || !botFormRef.current) return;
    leavingCreatePage.current = true;
    navigate(`/home/bots?id=${encodeURIComponent(newBotId)}`);
  }

  async function saveBasicInfo(values: EntityBasicInfoValues) {
    try {
      const result = await backendClient.updateBot(
        id,
        {
          name: values.name,
          description: values.description,
        },
        bot?.config_revision,
      );
      botFormRef.current?.advanceRevision(
        bot?.config_revision,
        result?.revision,
      );
      setBot((current) =>
        current
          ? {
              ...current,
              ...values,
              config_revision: result?.revision ?? current.config_revision,
            }
          : current,
      );
      botFormRef.current?.syncBasicInfo(values);
      await refreshBots();
      toast.success(t('bots.saveSuccess'));
    } catch (error) {
      if ((error as { code?: string })?.code !== 'config_conflict')
        showBotError(error, t('bots.saveError'), t);
      throw error;
    }
  }

  function confirmDelete() {
    backendClient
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
    const leaveAction = t(formSaving ? 'bots.leavePage' : 'bots.discardDraft');
    return (
      <div className="flex h-full min-w-0 flex-col">
        {/* Header */}
        <div className="flex items-center justify-between pb-4 shrink-0">
          <h1 className="text-xl font-semibold">{t('bots.createBot')}</h1>
          {canManage && adapterLabel && (
            <Button
              type="submit"
              form="bot-form"
              data-guide="bot-submit"
              disabled={formSaving}
            >
              {t('common.submit')}
            </Button>
          )}
        </div>

        {/* Content */}
        <div className="min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden">
          <div className="mx-auto w-full min-w-0 max-w-7xl pb-8">
            <fieldset className="contents" disabled={!canManage}>
              <BotForm
                ref={botFormRef}
                initBotId={undefined}
                onFormSubmit={handleFormSubmit}
                onNewBotCreated={handleNewBotCreated}
                onDirtyChange={setFormDirty}
                onSavingChange={setFormSaving}
                guideEnabled={canManage}
                onAdapterLabelChange={setAdapterLabel}
              />
            </fieldset>
          </div>
        </div>
        {leave.state === 'blocked' && (
          <Dialog
            open
            onOpenChange={(open) => {
              if (!open) leave.reset();
            }}
          >
            <DialogContent>
              <DialogHeader>
                <DialogTitle>{leaveAction}</DialogTitle>
                <DialogDescription>
                  {t(
                    formSaving
                      ? 'bots.leaveWhileCreating'
                      : 'bots.leaveWarning',
                  )}
                </DialogDescription>
              </DialogHeader>
              <DialogFooter>
                <Button variant="outline" onClick={leave.reset}>
                  {t('common.cancel')}
                </Button>
                <Button
                  variant={formSaving ? 'default' : 'destructive'}
                  onClick={() => {
                    leavingCreatePage.current = true;
                    leave.proceed();
                  }}
                >
                  {leaveAction}
                </Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        )}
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
            <div className="flex shrink-0 items-center gap-2">
              {activeTab === 'config' && (
                <AdapterEventDebugDialog
                  key={id}
                  botId={id}
                  adapterLabel={adapterLabel}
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
