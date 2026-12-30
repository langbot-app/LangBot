import { useUnsavedChanges } from '@/app/home/components/assistant/unsaved-changes';
import { ReactNode, useContext, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ProcessorOverview,
  type ProcessorSummary,
  type ProcessorFocus,
} from './ProcessorOverview';
import { createPortal } from 'react-dom';
import { PageHeaderContext } from '@/app/home/components/app-shell/shell-bar';
import { useSearchParams, useLocation } from 'react-router-dom';
import {
  BarChart3,
  FlaskConical,
  Info,
  LayoutGrid,
  Save,
  Settings,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Card, CardHeader, CardContent } from '@/components/ui/card';
import { cn } from '@/lib/utils';

interface ProcessorMonitoringView {
  label: string;
  workbenchLabel: string;
  content: ReactNode;
}

export interface ProcessorDetailStatus {
  label: string;
  description?: string;
  tone: 'neutral' | 'success' | 'warning' | 'error';
}

interface ProcessorDetailWorkbenchProps {
  title: string;
  summary?: ProcessorSummary;
  titleBadge?: ReactNode;
  titleAction?: ReactNode;
  titleControls?: ReactNode;
  headerActions?: ReactNode;
  /** Hint badges shown right after the workbench/monitoring tabs. */
  hints?: ReactNode;
  /** Full-width notice between the header and the content. */
  banner?: ReactNode;
  status?: ProcessorDetailStatus | null;
  saveLabel: string;
  saveFormId: string;
  canSave: boolean;
  isDirty: boolean;
  isSaving: boolean;
  configTitle: string;
  configIcon?: ReactNode;
  configContent?: ReactNode;
  /** The config is a canvas: it fills the page and the controls go to the top bar. */
  canvas?: boolean;
  /** Somebody else is changing it: its controls cannot be used. */
  locked?: boolean;
  /** Controls shown at the right end of the config card header. */
  configActions?: ReactNode;
  debugTitle?: string;
  debugDescription?: string;
  debugContent?: ReactNode;
  debugConnected?: boolean;
  debugConnectedLabel?: string;
  debugDisconnectedLabel?: string;
  unsavedLabel?: string;
  monitoring?: ProcessorMonitoringView;
}

export default function ProcessorDetailWorkbench({
  title,
  summary,
  titleBadge,
  titleAction,
  titleControls,
  headerActions,
  hints,
  banner,
  status,
  saveLabel,
  saveFormId,
  canSave,
  isDirty,
  isSaving,
  configTitle,
  configIcon,
  configContent,
  canvas = false,
  locked = false,
  configActions,
  debugTitle,
  debugDescription,
  debugContent,
  debugConnected,
  debugConnectedLabel,
  debugDisconnectedLabel,
  unsavedLabel,
  monitoring,
}: ProcessorDetailWorkbenchProps) {
  const [searchParams, setSearchParams] = useSearchParams();

  const { t } = useTranslation();
  const tab = searchParams.get('tab');
  const activeView =
    tab === 'logs' && monitoring
      ? 'monitoring'
      : summary && (!tab || tab === 'overview')
        ? 'overview'
        : 'workbench';
  const editing = activeView === 'workbench';
  // Leave drafts and the debug conversation intact when switching tabs, but
  // never start a debug connection just to open a processor or read its logs.
  const [visited, setVisited] = useState(editing || canvas);
  if (editing && !visited) setVisited(true);
  useUnsavedChanges(isDirty);
  const hasDebug = Boolean(debugTitle && debugContent);
  // Opening the assistant can turn a split view into a single pane. Keep
  // the pane the user was working in, unless the route explicitly changes.
  const location = useLocation();
  const [focus, setFocus] = useState<{ key: string; debug: boolean }>();
  const debugFirst =
    hasDebug && (focus?.key === location.key ? focus.debug : tab === 'debug');
  function rememberPane(debug: boolean) {
    if (debug !== debugFirst) setFocus({ key: location.key, debug });
  }
  const panel = useRef<HTMLDivElement>(null);
  const fromOverview = useRef(false);
  const section = searchParams.get('section');

  function selectTab(next: string, focus?: ProcessorFocus) {
    fromOverview.current =
      !!focus && !!document.activeElement?.matches(':focus-visible');
    setSearchParams(
      (current) => {
        const params = new URLSearchParams(current);
        params.set('tab', next);
        if (focus === 'tools') params.set('section', 'tools');
        else if (params.get('section') === 'tools') params.delete('section');
        return params;
      },
      { preventScrollReset: true },
    );
  }

  useEffect(() => {
    const root = panel.current;
    if (!root || !editing || canvas) return;
    const target =
      tab === 'debug'
        ? '[data-guide$="-form-debug"]'
        : section === 'tools'
          ? '[data-guide="agent-sections"],[data-guide="pipeline-section-extensions"]'
          : summary?.kind === 'agent' || summary?.kind === 'pipeline'
            ? '[data-testid="agent-config"],[data-testid="chat-config"]'
            : '[data-guide$="-form-config"]';
    // The runner form is rendered after its schema arrives.
    function reveal() {
      const element = root?.querySelector<HTMLElement>(target);
      if (!element) return false;
      // The overview button unmounts on activation. Move keyboard navigation
      // to the requested pane without taking focus from the tabs or a dialog.
      if (
        fromOverview.current &&
        (document.activeElement === document.body ||
          document.activeElement?.closest('[data-testid="processor-overview"]'))
      ) {
        const control = element.querySelector<HTMLElement>(
          tab === 'debug'
            ? 'textarea:enabled, input:enabled:not([type="file"]):not([type="hidden"])'
            : 'button:enabled, input:enabled:not([type="hidden"])',
        );
        if (!control) element.tabIndex = -1;
        (control ?? element).focus({ preventScroll: true });
      }
      fromOverview.current = false;
      element.scrollIntoView({ block: 'start' });
      return true;
    }
    if (reveal() || (summary?.kind !== 'agent' && summary?.kind !== 'pipeline'))
      return;
    const observer = new MutationObserver(() => {
      if (reveal()) observer.disconnect();
    });
    observer.observe(root, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [editing, canvas, section, tab, summary?.kind]);

  const header = useContext(PageHeaderContext);
  const group = cn(
    'flex items-center gap-1.5 transition-opacity empty:hidden @max-3xl/header:gap-1',
    locked && 'opacity-40',
  );
  const views = (monitoring || summary) && (
    <TabsList
      aria-label={
        monitoring
          ? `${monitoring.workbenchLabel} / ${monitoring.label}`
          : configTitle
      }
      className={cn(
        'max-w-full justify-start overflow-x-auto',
        canvas && 'h-8 shrink-0',
      )}
    >
      {summary && (
        <TabsTrigger value="overview" data-testid="processor-overview-tab">
          <LayoutGrid className="size-4 @max-lg/processor:hidden" />
          {t('monitoring.overview')}
        </TabsTrigger>
      )}
      <TabsTrigger
        value="workbench"
        data-testid="processor-editor-tab"
        className={cn(
          'gap-1.5',
          canvas
            ? 'px-2.5 @max-lg/header:px-2'
            : '@max-lg/processor:px-1.5 @max-lg/processor:text-xs',
        )}
      >
        <Settings
          className={cn('size-4', !canvas && '@max-lg/processor:hidden')}
        />
        <span className={cn(canvas && '@max-4xl/header:sr-only')}>
          {monitoring?.workbenchLabel ?? configTitle}
        </span>
        {isDirty && (
          <span className="size-1.5 rounded-full bg-amber-500">
            <span className="sr-only">{unsavedLabel}</span>
          </span>
        )}
      </TabsTrigger>
      {monitoring && (
        <TabsTrigger
          value="monitoring"
          className={cn(
            'gap-1.5',
            canvas
              ? 'px-2.5 @max-lg/header:px-2'
              : '@max-lg/processor:px-1.5 @max-lg/processor:text-xs',
          )}
          data-guide={`${saveFormId}-monitoring`}
        >
          <BarChart3
            className={cn('size-4', !canvas && '@max-lg/processor:hidden')}
          />
          <span className={cn(canvas && '@max-4xl/header:sr-only')}>
            {monitoring.label}
          </span>
        </TabsTrigger>
      )}
    </TabsList>
  );
  const statusBadge = status && (
    <Tooltip>
      <TooltipTrigger asChild>
        <Badge
          variant="outline"
          role="status"
          aria-label={status.label}
          tabIndex={0}
          className={cn(
            'rounded-full',
            !canvas &&
              status.tone === 'success' &&
              '@max-lg/processor:size-6 @max-lg/processor:p-0',
            status.tone === 'success' &&
              'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300',
            status.tone === 'warning' &&
              'border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300',
            status.tone === 'error' &&
              'border-destructive/30 bg-destructive/10 text-destructive',
            status.tone === 'neutral' &&
              'border-border bg-muted/50 text-muted-foreground',
          )}
        >
          <span
            className={cn(
              'size-1.5 rounded-full',
              status.tone === 'success' && 'bg-emerald-500',
              status.tone === 'warning' && 'bg-amber-500',
              status.tone === 'error' && 'bg-destructive',
              status.tone === 'neutral' && 'animate-pulse bg-muted-foreground',
            )}
          />
          <span
            className={cn(
              canvas && '@max-3xl/header:sr-only',
              !canvas &&
                status.tone === 'success' &&
                '@max-lg/processor:sr-only',
            )}
          >
            {status.label}
          </span>
        </Badge>
      </TooltipTrigger>
      <TooltipContent side="bottom" className="max-w-72">
        <p className="font-medium">{status.label}</p>
        {status.description && (
          <p className="mt-1 font-normal opacity-80">{status.description}</p>
        )}
      </TooltipContent>
    </Tooltip>
  );
  const saveButton = canSave && editing && (
    <Button
      type="submit"
      size={canvas ? 'sm' : 'default'}
      className={
        canvas
          ? '@max-lg/header:size-8 @max-lg/header:min-w-8 @max-lg/header:px-0'
          : undefined
      }
      form={saveFormId}
      data-guide={`${saveFormId}-save`}
      disabled={!isDirty || isSaving || locked}
    >
      {canvas && <Save className="hidden size-4 @max-lg/header:block" />}
      <span className={canvas ? '@max-lg/header:sr-only' : undefined}>
        {saveLabel}
      </span>
    </Button>
  );

  const configPanel = canvas ? (
    <div
      role="region"
      aria-label={configTitle}
      data-guide={`${saveFormId}-config`}
      className="h-full min-h-0 min-w-0"
    >
      {configContent}
    </div>
  ) : (
    <Card
      role="region"
      aria-label={configTitle}
      onFocusCapture={() => rememberPane(false)}
      data-guide={`${saveFormId}-config`}
      className={cn(
        'min-h-0 h-full min-w-0 gap-0 overflow-hidden rounded-none border-0 bg-transparent py-0 @2xl/processor:rounded-(--lb-radius-card) @2xl/processor:border @2xl/processor:border-border/70 @2xl/processor:bg-card',
        debugFirst && '@max-2xl/processor:hidden',
      )}
    >
      <CardHeader className="flex min-h-13 flex-wrap shrink-0 flex-row items-center gap-2 px-1 py-2 font-semibold @2xl/processor:px-4">
        {configIcon ?? <Settings className="size-4" />}
        <span className="truncate">{configTitle}</span>
        {isDirty && (
          <span className="ml-auto flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
            <span className="size-1.5 rounded-full bg-amber-500" />
            {unsavedLabel}
          </span>
        )}
        {configActions && (
          <div
            className={cn(
              'flex shrink-0 items-center gap-2',
              !isDirty && 'ml-auto',
            )}
          >
            {configActions}
          </div>
        )}
      </CardHeader>
      {titleControls && (
        <div className="shrink-0 px-1 pt-2 @2xl/processor:px-4">
          {titleControls}
        </div>
      )}
      <CardContent className="min-h-0 min-w-0 flex-1 overflow-hidden px-1 pt-2 @2xl/processor:px-4">
        {configContent}
      </CardContent>
    </Card>
  );

  return (
    <Tabs
      value={activeView}
      onValueChange={(value) =>
        selectTab(
          value === 'monitoring'
            ? 'logs'
            : value === 'overview'
              ? 'overview'
              : 'config',
        )
      }
      className="@container/processor flex h-full min-h-0 min-w-0 flex-col gap-0"
    >
      {canvas ? (
        header &&
        createPortal(
          <>
            <h1 className="sr-only">{title}</h1>
            <div
              inert={locked}
              className={cn('contents', locked && '[&>*]:opacity-40')}
            >
              {titleAction}
            </div>
            {views}
            {hints}
            {statusBadge}
            <div className="ml-auto flex shrink-0 items-center gap-1.5 @max-3xl/header:gap-1">
              <div inert={locked} className={group}>
                {editing && configActions}
              </div>
              {saveButton}
              <div inert={locked} className={group}>
                {editing && headerActions}
              </div>
            </div>
          </>,
          header,
        )
      ) : (
        <div className="flex shrink-0 flex-col gap-3 pb-4">
          <div className="flex items-center gap-2">
            <h1
              className="min-w-0 truncate text-xl font-semibold"
              title={title}
            >
              {title}
            </h1>
            {titleAction}
            {editing && titleBadge && (
              <div className="@max-lg/processor:hidden">{titleBadge}</div>
            )}
            {editing && statusBadge}
            <div className="ml-auto flex shrink-0 items-center gap-1">
              {saveButton}
              {editing && headerActions}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {views}
            {editing && hints}
            {editing && hasDebug && (
              <Button
                type="button"
                variant="outline"
                className="ml-auto h-9 @2xl/processor:hidden"
                data-testid="processor-toggle-panel"
                onClick={() => selectTab(debugFirst ? 'config' : 'debug')}
              >
                {debugFirst ? <Settings /> : <FlaskConical />}
                {debugFirst ? configTitle : debugTitle}
              </Button>
            )}
          </div>
        </div>
      )}
      {banner && (
        <div className="shrink-0 empty:hidden [&:has(>*)]:pb-3">{banner}</div>
      )}

      {summary && (
        <TabsContent
          value="overview"
          className="min-h-0 overflow-y-auto overscroll-contain"
        >
          <ProcessorOverview
            summary={summary}
            dirty={isDirty}
            canTest={hasDebug && status?.tone !== 'error'}
            open={(focus) =>
              selectTab(focus === 'debug' ? 'debug' : 'config', focus)
            }
          />
        </TabsContent>
      )}

      {monitoring && (
        <TabsContent
          value="monitoring"
          className={cn(
            // Phones scroll the whole log page; wide screens scroll inside it.
            'mt-0 min-h-0 flex-1 overflow-y-auto lg:overflow-hidden',
            canvas && 'p-4',
          )}
        >
          <Card
            role="region"
            aria-label={monitoring.label}
            className="@container/history min-h-full min-w-0 gap-0 border-0 bg-transparent p-0 shadow-none lg:h-full lg:min-h-0 lg:overflow-y-auto"
          >
            {monitoring.content}
          </Card>
        </TabsContent>
      )}

      {visited && (
        <TabsContent
          ref={panel}
          value="workbench"
          forceMount
          className={cn(
            'mt-0 min-h-0 flex-1 overflow-hidden data-[state=inactive]:hidden',
            // A lone canvas fills the width; nothing scrolls here on desktop.
            canvas && '[scrollbar-gutter:auto]!',
          )}
        >
          <div
            className={cn(
              'grid h-full min-h-0 grid-rows-[minmax(0,1fr)]',
              canvas ? 'h-full' : 'gap-4',
              hasDebug
                ? '@2xl/processor:grid-cols-[minmax(19rem,0.72fr)_minmax(0,1.28fr)]'
                : 'grid-cols-1',
            )}
          >
            {hasDebug && (
              <Card
                role="region"
                aria-label={debugTitle}
                onFocusCapture={() => rememberPane(true)}
                data-guide={`${saveFormId}-debug`}
                className={cn(
                  'min-h-0 min-w-0 gap-0 overflow-hidden border border-border/70 bg-muted/60 py-0',
                  !debugFirst && '@max-2xl/processor:hidden',
                )}
              >
                <CardHeader className="flex min-h-13 shrink-0 items-center justify-between gap-3 px-4 py-2">
                  <div className="flex min-w-0 items-center gap-2 font-medium">
                    <FlaskConical className="size-4 shrink-0" />
                    <span className="truncate">{debugTitle}</span>
                    {debugDescription && (
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon"
                            aria-label={debugDescription}
                            className="size-6 shrink-0 text-muted-foreground"
                          >
                            <Info className="size-4" />
                          </Button>
                        </TooltipTrigger>
                        <TooltipContent className="max-w-xs whitespace-normal leading-relaxed">
                          {debugDescription}
                        </TooltipContent>
                      </Tooltip>
                    )}
                  </div>
                  {debugConnected !== undefined && (
                    <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                      <span
                        className={cn(
                          'size-2 rounded-full',
                          debugConnected ? 'bg-emerald-500' : 'bg-destructive',
                        )}
                      />
                      {debugConnected
                        ? debugConnectedLabel
                        : debugDisconnectedLabel}
                    </span>
                  )}
                </CardHeader>
                <CardContent className="min-h-0 min-w-0 flex-1 overflow-hidden px-0">
                  {debugContent}
                </CardContent>
              </Card>
            )}

            {configPanel}
          </div>
        </TabsContent>
      )}
    </Tabs>
  );
}
