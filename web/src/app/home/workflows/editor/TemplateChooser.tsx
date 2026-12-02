import { useTranslation } from 'react-i18next';
import {
  FilePlus2,
  Globe,
  MessageSquareText,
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
  onAskAi: () => void;
}) {
  const { t } = useTranslation();
  const { setGraph, select, resources } = useEditor();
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
  };
  return (
    <Card
      className="pointer-events-auto max-h-full w-[34rem] max-w-[calc(100%-1.5rem)] gap-4 overflow-y-auto py-4 shadow-lg @3xl/editor:py-5"
      data-testid="workflow-template-chooser"
    >
      <CardHeader className="px-5">
        <CardTitle className="text-base">
          {t('workflows.presets.title')}
        </CardTitle>
        <CardDescription className="@max-3xl/editor:hidden">
          {t('workflows.presets.hint')}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-2 px-5">
        <Button
          type="button"
          variant="outline"
          data-testid="workflow-build-with-ai"
          className="h-auto w-full items-start justify-start gap-3 border-primary/40 px-3 py-2.5 text-left font-normal whitespace-normal"
          onClick={onAskAi}
        >
          <span className="grid size-8 shrink-0 place-items-center rounded-md border bg-background text-[#2288ee]">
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
        {TEMPLATES.map(({ preset, icon: Icon }) => (
          <Button
            key={preset}
            type="button"
            variant="outline"
            data-testid={`workflow-preset-${preset}`}
            className="h-auto w-full items-start justify-start gap-3 px-3 py-2.5 text-left font-normal whitespace-normal"
            onClick={() => apply(preset)}
          >
            <span className="grid size-8 shrink-0 place-items-center rounded-md border bg-background text-[#2288ee]">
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
  );
}
