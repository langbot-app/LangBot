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
  Cable,
  SlidersHorizontal,
  ArrowLeft,
  LayoutDashboard,
  FileText,
  Users,
  RefreshCw,
  Trash2,
  Loader2,
  PanelBottom,
  MessageCircle,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { toast } from 'sonner';
import { showBotError } from './bot-error';
import { useCurrentWorkspace } from '@/app/infra/http';
import { singleChatId } from './chat-readiness';
import BotOverview from './BotOverview';
import AdapterIcon from './components/bot-form/AdapterIcon';
import { extractI18nObject } from '@/i18n/I18nProvider';
import BotReplies from './BotReplies';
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
  const [bot, setBot] = useState<Bot | null>(null);
  const chatId = singleChatId(bot?.event_bindings);
  const [replyDirty, setReplyDirty] = useState(false);
  const [routeChanged, setRouteChanged] = useState(false);
  const requestedTab = searchParams.get('tab');
  // Adapters that can publish a custom menu (WeChat Official Account) get a menu tab.
  const [supportsMenu, setSupportsMenu] = useState(false);
  const [supportedEvents, setSupportedEvents] = useState<string[]>();
  // Old links from execution details, upgrade checks and session history can
  // carry a route draft or section without naming an editor.
  const routingLink =
    searchParams.has('routeChat') ||
    ['routes', 'plugins', 'policy'].includes(searchParams.get('section') || '');
  const activeTab =
    requestedTab === 'replies' &&
    canManage &&
    chatId &&
    (!routeChanged || replyDirty)
      ? 'replies'
      : canViewMonitoring &&
          (requestedTab === 'logs' || requestedTab === 'sessions')
        ? requestedTab
        : requestedTab === 'menu' && supportsMenu
          ? 'menu'
          : requestedTab === 'advanced' || routingLink
            ? 'advanced'
            : requestedTab === 'config'
              ? 'config'
              : 'overview';
  const inForm = activeTab === 'config' || activeTab === 'advanced';
  const editing = inForm || activeTab === 'replies';
  const setActiveTab = (
    tab: string,
    section?: 'routes' | 'plugins',
    ruleId?: string,
  ) =>
    setSearchParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        for (const key of ['section', 'routeChat', 'routeTarget', 'ruleId'])
          next.delete(key);
        if (section) next.set('section', section);
        if (ruleId) next.set('ruleId', ruleId);
        if (tab === 'overview') next.delete('tab');
        else next.set('tab', tab);
        return next;
      },
      { replace: true },
    );
  const [adapterLabel, setAdapterLabel] = useState('');
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [basicInfoOpen, setBasicInfoOpen] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [isRefreshingSessions, setIsRefreshingSessions] = useState(false);
  const sessionMonitorRef = useRef<BotSessionMonitorHandle>(null);
  const botFormRef = useRef<BotFormHandle>(null);

  useEffect(() => {
    const adapterName = bot?.adapter;
    setSupportedEvents(undefined);
    if (!adapterName) return;
    let cancelled = false;
    httpClient
      .getAdapter(adapterName)
      .then((res) => {
        if (cancelled) return;
        setSupportedEvents(res.adapter.spec.supported_events ?? []);
        if (res.adapter.label)
          setAdapterLabel(extractI18nObject(res.adapter.label));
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
  const [edits, setEdits] = useState({ platform: false, advanced: false });
  const formDirty = edits.platform || edits.advanced;
  const currentDirty =
    activeTab === 'advanced' ? edits.advanced : edits.platform;
  useUnsavedChanges(formDirty || replyDirty);

  // Enable state managed here so the header switch works
  const [botEnabled, setBotEnabled] = useState(true);
  const [isTogglingEnable, setIsTogglingEnable] = useState(false);
  const [enableLoaded, setEnableLoaded] = useState(false);

  // Fetch bot enable state
  useEffect(() => {
    if (!isCreateMode) {
      setLoadFailed(false);
      httpClient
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
        const result = await httpClient.updateBot(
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
    httpClient.getBot(id).then((res) => {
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
    navigate(`/home/bots?id=${encodeURIComponent(newBotId)}`, {
      replace: true,
    });
  }

  async function saveBasicInfo(values: EntityBasicInfoValues) {
    try {
      const result = await httpClient.updateBot(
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

  if (isCreateMode) {
    return (
      <section className="@container h-full min-w-0 overflow-y-auto overscroll-contain">
        <fieldset className="contents" disabled={!canManage}>
          <BotForm
            onFormSubmit={handleFormSubmit}
            onNewBotCreated={handleNewBotCreated}
            guideEnabled={canManage}
          />
        </fieldset>
      </section>
    );
  }

  if (loadFailed)
    return (
      <EntityLoadState error onRetry={() => setLoadAttempt((n) => n + 1)} />
    );
  if (!enableLoaded || !bot) return <EntityLoadState />;
  const platform =
    bots.find((item) => item.id === id)?.platform ||
    adapterLabel ||
    bot.adapter;

  // ==================== Edit Mode ====================
  return (
    <>
      <div
        className={cn(
          '@container/bot mx-auto flex h-full min-w-0 w-full flex-col',
          !editing && 'max-w-[1104px]',
        )}
      >
        {/* Sticky Header: title + enable switch + save button */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 pb-4 @lg/bot:pt-3">
          <div className="flex min-w-0 max-w-full flex-1 basis-40 items-center gap-2 @lg/bot:gap-3">
            <AdapterIcon
              name={bot.adapter}
              className="size-10 shrink-0 rounded-xl object-contain @max-lg/bot:hidden"
            />
            <div className="flex min-w-0 items-center gap-1 @max-lg/bot:flex-1">
              <h1
                title={bot.name}
                className="truncate text-xl font-semibold tracking-tight @lg/bot:text-[26px]"
              >
                {bot?.name || t('bots.editBot')}
              </h1>
              {canManage && (
                <EntityTitleEditButton onClick={() => setBasicInfoOpen(true)} />
              )}
            </div>
            {enableLoaded && (
              <div className="flex shrink-0 items-center gap-2">
                <Badge
                  status={
                    isTogglingEnable
                      ? 'pending'
                      : botEnabled
                        ? 'enabled'
                        : 'disabled'
                  }
                  className="gap-1.5 rounded-full @max-lg/bot:sr-only"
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
              {inForm && (
                <AdapterEventDebugDialog
                  key={id}
                  botId={id}
                  adapterLabel={adapterLabel || platform}
                />
              )}
              <Button
                type="submit"
                form="bot-form"
                disabled={
                  !enableLoaded ||
                  !currentDirty ||
                  isTogglingEnable ||
                  (activeTab === 'advanced' && routeChanged && replyDirty)
                }
                className={!inForm ? 'hidden' : ''}
                data-guide="bot-config-save"
              >
                {t(
                  currentDirty && !botEnabled && activeTab === 'config'
                    ? 'bots.saveAndEnable'
                    : 'common.save',
                )}
              </Button>
              {!editing && (
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  title={t('common.delete')}
                  className="text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                  onClick={() => setShowDeleteConfirm(true)}
                >
                  <Trash2 className="size-4" aria-hidden />
                  <span className="sr-only">{t('common.delete')}</span>
                </Button>
              )}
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
          <div className="flex min-w-0 shrink-0 flex-wrap items-center gap-2">
            {editing && (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => setActiveTab('overview')}
              >
                <ArrowLeft />
                {t('botWorkspace.back')}
              </Button>
            )}
            <TabsList
              aria-label={editing ? t('bots.configuration') : bot.name}
              className="min-w-0 max-w-full justify-start overflow-x-auto [&>[role=tab]]:flex-none @max-md/bot:[&_svg]:hidden @max-md/bot:[&>[role=tab]]:text-xs @max-md/bot:[&>[role=tab]]:px-2 @max-md/bot:[&>[role=tab]]:whitespace-normal @max-md/bot:[&>[role=tab]]:flex-auto @max-md/bot:[&>[role=tab]]:wrap-anywhere @max-md/bot:h-auto @max-md/bot:[&>[role=tab]]:min-h-9"
            >
              {editing ? (
                <>
                  <TabsTrigger value="config" className="gap-1.5">
                    <Cable />
                    {t('botWorkspace.platform')}
                    {edits.platform && (
                      <span
                        aria-label={t('pipelines.unsavedChanges')}
                        className="size-1.5 rounded-full bg-primary"
                      />
                    )}
                  </TabsTrigger>
                  {chatId && canManage && (
                    <TabsTrigger
                      value="replies"
                      disabled={routeChanged && !replyDirty}
                      className="gap-1.5"
                    >
                      <MessageCircle /> {t('botWorkspace.replies')}
                      {replyDirty && (
                        <span
                          aria-label={t('pipelines.unsavedChanges')}
                          className="size-1.5 rounded-full bg-primary"
                        />
                      )}
                    </TabsTrigger>
                  )}
                  <TabsTrigger value="advanced" className="gap-1.5">
                    <SlidersHorizontal />
                    {t('botWorkspace.advanced')}
                    {edits.advanced && (
                      <span
                        aria-label={t('pipelines.unsavedChanges')}
                        className="size-1.5 rounded-full bg-primary"
                      />
                    )}
                  </TabsTrigger>
                </>
              ) : (
                <>
                  <TabsTrigger value="overview" className="gap-1.5">
                    <LayoutDashboard />
                    {t('monitoring.overview')}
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
                </>
              )}
            </TabsList>
            {activeTab === 'sessions' && (
              <button
                type="button"
                aria-label={t('bots.sessionMonitor.refresh')}
                title={t('bots.sessionMonitor.refresh')}
                className="inline-flex size-9 cursor-pointer items-center justify-center rounded-xl text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:pointer-events-none disabled:opacity-50"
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

          <TabsContent
            value="overview"
            className="mt-4 min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain"
          >
            <BotOverview
              bot={bot}
              platform={platform}
              supportedEvents={supportedEvents}
              open={setActiveTab}
              dirty={
                edits.advanced
                  ? 'advanced'
                  : edits.platform
                    ? 'config'
                    : undefined
              }
              replyDirty={replyDirty}
              routeChanged={routeChanged}
            />
          </TabsContent>

          {/* A single form owns the platform and advanced settings. Keep its
              draft mounted across switches, including trips to the overview. */}
          <TabsContent
            data-bot-editor
            value={activeTab === 'advanced' ? 'advanced' : 'config'}
            forceMount={formDirty ? true : undefined}
            className="data-[state=inactive]:hidden mt-4 min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden lg:overflow-hidden"
          >
            <div className="min-h-0 min-w-0 pb-4 lg:h-full lg:pb-0">
              <fieldset className="contents" disabled={!canManage}>
                <BotForm
                  ref={botFormRef}
                  initBotId={id}
                  enabled={botEnabled}
                  onFormSubmit={handleFormSubmit}
                  onNewBotCreated={handleNewBotCreated}
                  onDirtyChange={setEdits}
                  onAdapterLabelChange={setAdapterLabel}
                  active={inForm}
                  onRouteChange={setRouteChanged}
                  replyDirty={replyDirty}
                  advanced={activeTab === 'advanced'}
                  guideEnabled={canManage}
                />
              </fieldset>
            </div>
          </TabsContent>

          {chatId && canManage && (
            <TabsContent
              value="replies"
              forceMount={replyDirty ? true : undefined}
              className="mt-4 min-h-0 min-w-0 flex-1 overflow-hidden data-[state=inactive]:hidden"
            >
              <BotReplies
                key={chatId}
                chatId={chatId}
                botId={id}
                active={activeTab === 'replies'}
                onDirtyChange={setReplyDirty}
              />
            </TabsContent>
          )}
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
            <TabsContent
              value="sessions"
              className="flex-1 min-h-0 mt-4 overflow-hidden"
            >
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
            <DialogDescription>
              {t('bots.deleteConfirmation')}
              <span className="mt-2 block font-medium text-foreground wrap-anywhere">
                {bot?.name || id}
              </span>
            </DialogDescription>
          </DialogHeader>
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
