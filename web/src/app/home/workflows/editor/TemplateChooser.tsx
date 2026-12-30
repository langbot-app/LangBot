import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  FilePlus2,
  Globe,
  MessageSquareText,
  LayoutTemplate,
  Sparkles,
  Split,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { presetGraph, type WorkflowPreset } from '../lib/presets';
import { withInstructions } from '../lib/agent';
import { startsOf } from '../lib/flow';
import { layout } from '../lib/layout';
import { useEditor } from './EditorContext';
import { useDefaultAgent } from './useDefaultAgent';
import { backendClient } from '@/app/infra/http';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import MarketWorkflowCard from '../market/MarketWorkflowCard';
import WorkflowLibraryDialog from '../market/WorkflowLibraryDialog';
import { useApplyTemplate } from '../market/useApplyTemplate';

const TEMPLATES: { preset: WorkflowPreset; icon: typeof Split }[] = [
  { preset: 'intent', icon: Split },
  { preset: 'keyword', icon: MessageSquareText },
  { preset: 'api', icon: Globe },
];

/** Offered while a workflow has nothing but its trigger. */
export default function TemplateChooser({
  onDismiss,
  onAskAi,
}: {
  onDismiss: () => void;
  /** Describe it to the assistant instead. */
  onAskAi?: () => void;
}) {
  const { t } = useTranslation();
  const { setGraph, select, resources, refit } = useEditor();
  const newAgent = useDefaultAgent();
  const apply = (preset: WorkflowPreset) => {
    setGraph((current) => {
      const agent = newAgent();
      const next = presetGraph(preset, t, agent, (text) =>
        withInstructions(agent, resources.runners, text),
      );
      const start = startsOf(current)[0];
      return layout({
        ...next,
        nodes: next.nodes.map((node) =>
          node.type === 'start' && start ? { ...start, id: node.id } : node,
        ),
      });
    });
    select(null);
    refit?.();
  };
  const applyTemplate = useApplyTemplate();
  const [market, setMarket] = useState<LibraryWorkflow[]>([]);
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [picked, setPicked] = useState<LibraryWorkflow | null>(null);
  useEffect(() => {
    let alive = true;
    backendClient
      .listLibraryWorkflows({ sort: 'popular', page_size: 3 })
      .then((res) => alive && setMarket(res.workflows ?? []))
      // Offline or no LangBot Space: the built-in templates are enough.
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);
  const openLibrary = (item: LibraryWorkflow | null) => {
    setPicked(item);
    setLibraryOpen(true);
  };
  return (
    <>
      <Card
        className="pointer-events-auto max-h-full w-[35rem] border border-border/80 bg-card max-w-[calc(100%-1.5rem)] gap-4 overflow-y-auto overscroll-contain rounded-(--lb-radius-card) py-4 shadow-(--lb-shadow-popup) @3xl/editor:py-6"
        data-testid="workflow-template-chooser"
      >
        <CardHeader className="px-5">
          <CardTitle className="text-lg">
            {t('workflows.presets.title')}
          </CardTitle>
          <CardDescription className="@max-3xl/editor:hidden">
            {t('workflows.presets.hint')}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 px-4">
          {onAskAi && (
            <Button
              type="button"
              variant="ghost"
              data-testid="workflow-build-with-ai"
              className="h-auto w-full items-start justify-start gap-3 bg-(--lb-selection) text-(--lb-link) hover:bg-(--lb-selection) hover:text-(--lb-link) px-4 py-4 text-left font-normal whitespace-normal"
              onClick={onAskAi}
            >
              <span className="grid size-8 shrink-0 place-items-center rounded-xl bg-card text-(--lb-link)">
                <Sparkles className="size-4" />
              </span>
              <span className="min-w-0 space-y-0.5">
                <span className="block text-sm font-medium">
                  {t('workflows.ai.title')}
                </span>
                <span className="block text-xs leading-relaxed text-muted-foreground">
                  {t('workflows.ai.description')}
                </span>
              </span>
            </Button>
          )}
          <div className="space-y-1">
            {TEMPLATES.map(({ preset, icon: Icon }) => (
              <Button
                key={preset}
                type="button"
                variant="ghost"
                data-testid={`workflow-preset-${preset}`}
                className="h-auto w-full items-center justify-start gap-3 px-3 py-3 text-left font-normal whitespace-normal"
                onClick={() => apply(preset)}
              >
                <span className="grid size-8 shrink-0 place-items-center rounded-xl bg-card text-(--lb-link)">
                  <Icon className="size-4" />
                </span>
                <span className="min-w-0 space-y-0.5">
                  <span className="block text-sm font-medium">
                    {t(`workflows.presets.${preset}.title`)}
                  </span>
                  <span className="block text-xs leading-relaxed text-muted-foreground">
                    {t(`workflows.presets.${preset}.description`)}
                  </span>
                </span>
              </Button>
            ))}
          </div>
          {market.length > 0 && (
            <div
              className="space-y-2 pt-2"
              data-testid="workflow-market-section"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs font-medium text-muted-foreground">
                  {t('workflows.market.title')}
                </span>
                <Button
                  type="button"
                  variant="link"
                  size="sm"
                  className="h-auto p-0 text-xs"
                  data-testid="workflow-market-browse"
                  onClick={() => openLibrary(null)}
                >
                  <LayoutTemplate className="size-3.5" />
                  {t('workflows.market.browse')}
                </Button>
              </div>
              {market.map((item) => (
                <MarketWorkflowCard
                  key={item.workflow_id}
                  item={item}
                  compact
                  onClick={() => openLibrary(item)}
                />
              ))}
            </div>
          )}
          <Button
            type="button"
            variant="ghost"
            className="w-full text-muted-foreground"
            data-testid="workflow-preset-blank"
            onClick={onDismiss}
          >
            <FilePlus2 className="size-4" />
            {t('workflows.presets.blank.title')}
          </Button>
        </CardContent>
      </Card>
      <WorkflowLibraryDialog
        open={libraryOpen}
        onOpenChange={setLibraryOpen}
        initial={picked}
        onUse={(item) => applyTemplate(item)}
      />
    </>
  );
}
