import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';
import { Button } from '@/components/ui/button';
import type { WorkflowStep } from '@/app/infra/entities/api';
import { STEP_META } from '../lib/catalog';
import { addStep, childAt } from '../lib/flow';
import { useEditor } from './EditorContext';
import { Field } from './fields';
import { actionLabel, useEventActions } from './useEventActions';

/** What the event of a start lets you do, one tap away. */
export default function EventActions({ step }: { step: WorkflowStep }) {
  const { t } = useTranslation();
  const { graph, setGraph, select } = useEditor();
  const actions = useEventActions()([step]);
  if (!actions.length) return null;
  return (
    <Field
      label={t('workflows.eventActions.title')}
      hint={t('workflows.eventActions.hint')}
    >
      <div className="flex flex-wrap gap-1.5" data-testid="event-actions">
        {actions.map((action) => {
          const Icon = STEP_META[action.type].icon;
          const label = actionLabel(action, t);
          return (
            <Button
              key={action.tool.name}
              type="button"
              variant="outline"
              size="sm"
              className="h-8 gap-1.5 px-2.5 text-xs font-normal"
              title={
                action.unsupported
                  ? t('workflows.platform.unsupported')
                  : undefined
              }
              onClick={() => {
                const base = step.position ?? { x: 0, y: 0 };
                const added = addStep(
                  graph,
                  action.type,
                  label,
                  { x: base.x, y: base.y + 240 },
                  { from: step.id },
                );
                setGraph(() => ({
                  ...added.graph,
                  nodes: added.graph.nodes.map((node) =>
                    node.id === added.id
                      ? {
                          ...node,
                          config: { ...node.config, ...action.config },
                        }
                      : node,
                  ),
                }));
                select(added.id);
              }}
            >
              <Icon
                className={
                  action.unsupported ? 'size-3.5 opacity-40' : 'size-3.5'
                }
              />
              <span className={action.unsupported ? 'opacity-50' : undefined}>
                {label}
              </span>
              <Plus className="size-3 text-muted-foreground" />
            </Button>
          );
        })}
      </div>
      {childAt(graph, { from: step.id }) && (
        <p className="text-xs text-muted-foreground">
          {t('workflows.eventActions.before')}
        </p>
      )}
    </Field>
  );
}
