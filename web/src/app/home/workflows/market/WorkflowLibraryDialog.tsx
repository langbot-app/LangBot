import { spaceLink } from '@/lib/space-link';
import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ExternalLink, Loader2, Search } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { backendClient } from '@/app/infra/http';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import { pickLocale } from '../lib/market';
import MarketWorkflowCard from './MarketWorkflowCard';
import ReadonlyFlow from './ReadonlyFlow';
import {
  TRIGGER_KINDS,
  requirementLabel,
  triggerLabel,
  triggerSummary,
} from './labels';

let spaceWebUrl: Promise<string> | null = null;

/** The LangBot Space web address this instance talks to. */
export function useSpaceWebUrl(): string {
  const [url, setUrl] = useState('https://space.langbot.app');
  useEffect(() => {
    spaceWebUrl ??= backendClient
      .getSpaceShareContext()
      .then((ctx) => ctx.space_web_url || 'https://space.langbot.app')
      .catch(() => 'https://space.langbot.app');
    let alive = true;
    void spaceWebUrl.then((value) => alive && setUrl(value.replace(/\/$/, '')));
    return () => {
      alive = false;
    };
  }, []);
  return url;
}

function templatePath(item: LibraryWorkflow): string {
  return `/templates/workflows/${encodeURIComponent(item.author)}/${encodeURIComponent(item.name)}`;
}

/** Details of one template, with its canvas. */
export function MarketWorkflowPreview({
  item,
  busy,
  onUse,
  useLabel,
}: {
  item: LibraryWorkflow;
  busy?: boolean;
  onUse?: () => void;
  useLabel?: string;
}) {
  const { t, i18n } = useTranslation();
  const space = useSpaceWebUrl();
  const summary = item.summary;
  return (
    <div
      className="flex min-h-0 flex-1 flex-col gap-3 wrap-anywhere md:overflow-y-auto"
      data-testid="workflow-market-preview"
    >
      <div className="flex flex-wrap items-start gap-3">
        <span className="grid size-10 shrink-0 place-items-center rounded-(--lb-radius-button) bg-muted text-xl">
          {item.emoji || '🧭'}
        </span>
        <div className="min-w-32 flex-1">
          <div className="text-base font-medium">
            {pickLocale(item.label, i18n.language) || item.name}
          </div>
          <div className="text-xs text-muted-foreground">
            @{item.author} · v{item.version} ·{' '}
            {t('workflows.market.uses', { count: item.use_count })}
          </div>
        </div>
        {onUse && (
          <Button
            type="button"
            disabled={busy || !item.graph}
            data-testid="workflow-market-use"
            onClick={onUse}
          >
            {busy && <Loader2 className="size-4 animate-spin" />}
            {useLabel ?? t('workflows.market.use')}
          </Button>
        )}
      </div>
      <p className="text-sm leading-relaxed text-muted-foreground">
        {pickLocale(item.description, i18n.language)}
      </p>
      <div className="flex flex-wrap items-center gap-1.5 text-xs">
        {triggerSummary(t, item).map((text) => (
          <Badge key={text} variant="secondary" className="font-normal">
            {text}
          </Badge>
        ))}
        <Badge variant="outline" className="font-normal">
          {t('workflows.market.steps', { count: summary?.step_count ?? 0 })}
        </Badge>
        {(summary?.requirements ?? []).length > 0 && (
          <span className="ml-1 text-muted-foreground">
            {t('workflows.market.requirementsTitle')}{' '}
            {summary.requirements
              .map((name) => requirementLabel(t, name))
              .join('、')}
          </span>
        )}
      </div>
      {item.graph ? (
        <ReadonlyFlow graph={item.graph} className="min-h-64 flex-1" />
      ) : (
        <div className="grid min-h-64 flex-1 place-items-center rounded-(--lb-radius-card) bg-muted/60 text-muted-foreground">
          <Loader2 className="size-5 animate-spin" />
        </div>
      )}
      {(summary?.settings ?? []).length > 0 && (
        <div className="text-xs text-muted-foreground">
          {t('workflows.market.settingsTitle')}{' '}
          {summary.settings.map((item) => item.label || item.key).join('、')}
        </div>
      )}
      <a
        href={spaceLink(space + templatePath(item), 'workflow_library')}
        target="_blank"
        rel="noopener noreferrer"
        className="inline-flex items-center gap-1 self-start text-xs text-muted-foreground hover:text-foreground"
      >
        <ExternalLink className="size-3" />
        {t('workflows.market.openInSpace')}
      </a>
    </div>
  );
}

/** Browse the LangBot Space template market and pick a workflow. */
export default function WorkflowLibraryDialog({
  open,
  onOpenChange,
  onUse,
  initial,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onUse: (item: LibraryWorkflow) => Promise<void> | void;
  /** Template to show first. */
  initial?: LibraryWorkflow | null;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [trigger, setTrigger] = useState('');
  const [items, setItems] = useState<LibraryWorkflow[] | null>(null);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState<LibraryWorkflow | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    const timer = setTimeout(() => {
      setError('');
      backendClient
        .listLibraryWorkflows({
          q: query.trim() || undefined,
          trigger: trigger || undefined,
          sort: 'popular',
          page_size: 60,
        })
        .then((res) => {
          if (!alive) return;
          setItems(res.workflows ?? []);
        })
        .catch(() => alive && setError(t('workflows.market.loadError')));
    }, 250);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [open, query, trigger, t]);

  useEffect(() => {
    if (open) setSelected(initial ?? null);
  }, [open, initial]);

  // The list has no graphs; fetch the one being looked at.
  const shown = useMemo(
    () => selected ?? items?.[0] ?? null,
    [selected, items],
  );
  const [detail, setDetail] = useState<LibraryWorkflow | null>(null);
  useEffect(() => {
    if (!open || !shown) return;
    if (shown.graph) {
      setDetail(shown);
      return;
    }
    let alive = true;
    setDetail({ ...shown });
    backendClient
      .getLibraryWorkflow(shown.author, shown.name)
      .then((res) => alive && setDetail(res.workflow))
      .catch(() => alive && setError(t('workflows.market.loadError')));
    return () => {
      alive = false;
    };
  }, [open, shown, t]);

  const use = async () => {
    if (!detail?.graph) return;
    setBusy(true);
    try {
      await onUse(detail);
      onOpenChange(false);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="flex h-[min(46rem,90dvh)] w-[min(72rem,calc(100vw-2rem))] max-w-none flex-col gap-4 overflow-hidden max-md:p-4 sm:max-w-none"
        data-testid="workflow-library-dialog"
      >
        <DialogHeader>
          <DialogTitle>{t('workflows.market.title')}</DialogTitle>
          <DialogDescription>{t('workflows.market.hint')}</DialogDescription>
        </DialogHeader>
        <div className="-m-1 flex min-h-0 flex-1 flex-col gap-4 p-1 max-md:overflow-y-auto md:flex-row">
          <div className="flex min-h-0 min-w-0 shrink-0 flex-col gap-2 md:w-72 lg:w-80">
            <div className="relative">
              <Search className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground" />
              <Input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder={t('workflows.market.search')}
                className="pl-8"
                data-testid="workflow-market-search"
              />
            </div>
            <ToggleGroup
              type="single"
              spacing={1}
              size="sm"
              value={trigger || 'all'}
              onValueChange={(value) =>
                setTrigger(!value || value === 'all' ? '' : value)
              }
              className="flex w-full flex-wrap justify-start"
            >
              <ToggleGroupItem value="all" className="text-xs">
                {t('workflows.market.allTriggers')}
              </ToggleGroupItem>
              {TRIGGER_KINDS.map((kind) => (
                <ToggleGroupItem key={kind} value={kind} className="text-xs">
                  {triggerLabel(t, kind)}
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
            <div className="space-y-2 overflow-y-auto p-1 max-md:max-h-48 md:min-h-0 md:flex-1">
              {error && (
                <p className="p-4 text-center text-sm text-destructive">
                  {error}
                </p>
              )}
              {!error && items === null && (
                <div className="grid place-items-center p-6">
                  <Loader2 className="size-5 animate-spin text-muted-foreground" />
                </div>
              )}
              {!error && items?.length === 0 && (
                <p className="p-4 text-center text-sm text-muted-foreground">
                  {t('workflows.market.empty')}
                </p>
              )}
              {items?.map((item) => (
                <MarketWorkflowCard
                  key={item.workflow_id}
                  item={item}
                  active={shown?.workflow_id === item.workflow_id}
                  onClick={() => setSelected(item)}
                />
              ))}
            </div>
          </div>
          <div className="flex min-w-0 flex-col max-md:shrink-0 md:min-h-0 md:flex-1">
            {detail ? (
              <MarketWorkflowPreview
                item={detail}
                busy={busy}
                onUse={() => void use()}
              />
            ) : null}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}
