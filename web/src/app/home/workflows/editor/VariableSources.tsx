import { useTranslation } from 'react-i18next';
import { ArrowRight, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import type { WorkflowStep } from '@/app/infra/entities/api';
import { stepById, upstreamStarts } from '../lib/flow';
import { dataLinks, removeReference, startColor } from '../lib/ports';
import { useEditor } from './EditorContext';
import { useFieldLabel, useStepTitle } from './summary';
import { useOutputLabel } from './variables';

/** Where the variables a step uses come from. */
export default function VariableSources({ step }: { step: WorkflowStep }) {
  const { t } = useTranslation();
  const { graph, setGraph, select, readOnly } = useEditor();
  const title = useStepTitle();
  const outputLabel = useOutputLabel();
  const fieldLabel = useFieldLabel();
  const links = dataLinks(graph).filter((link) => link.target === step.id);
  if (!links.length) return null;
  return (
    <div className="space-y-1 border-t pt-4" data-testid="variable-sources">
      <p className="pb-1 text-sm font-medium">
        {t('workflows.variables.sources')}
      </p>
      {links.map((link) => {
        const source = stepById(graph, link.source);
        if (!source) return null;
        return (
          <div key={link.id} className="flex items-center gap-1.5 text-xs">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 min-w-0 flex-1 justify-start gap-1.5 px-1.5 text-xs font-normal"
              onClick={() => select(source.id)}
            >
              <span
                className="size-2 shrink-0 rounded-full"
                style={{
                  backgroundColor: startColor(
                    graph,
                    upstreamStarts(graph, source.id)[0]?.id ?? '',
                  ),
                }}
              />
              <span className="truncate">
                {title(source)} · {outputLabel(link.key)}
              </span>
              <ArrowRight className="size-3 shrink-0 text-muted-foreground" />
              <span className="shrink-0 text-muted-foreground">
                {fieldLabel(step, link.field)}
              </span>
            </Button>
            {!readOnly && link.simple && (
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-6 text-muted-foreground"
                aria-label={t('workflows.canvas.removeLink')}
                onClick={() =>
                  setGraph((current) =>
                    removeReference(
                      current,
                      link.target,
                      link.field,
                      link.path,
                    ),
                  )
                }
              >
                <X className="size-3.5" />
              </Button>
            )}
          </div>
        );
      })}
    </div>
  );
}
