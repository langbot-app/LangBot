import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Layers2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import {
  applyBatchModels,
  batchModelTargets,
  modelKind,
  type ModelKind,
  type ModelScope,
  type ModelSelection,
} from '../lib/batch-models';
import { useEditor } from './EditorContext';
import { ModelSelect } from './fields';

const kinds: ModelKind[] = ['llm', 'tts', 'asr'];

export default function BatchModels() {
  const { t } = useTranslation();
  const { graph, setGraph, readOnly, preview, resources } = useEditor();
  const [open, setOpen] = useState(false);
  const [models, setModels] = useState<ModelSelection>({});
  const [scope, setScope] = useState<ModelScope>('all');
  const present = new Set(graph.nodes.map(modelKind));
  const targets = batchModelTargets(graph, models, scope);
  const targetIds = new Set(targets.map((step) => step.id));
  const skipped = graph.nodes.filter((step) => !targetIds.has(step.id));
  const available = {
    llm: resources.models,
    tts: resources.ttsModels,
    asr: resources.asrModels,
  };
  const valid = kinds.every(
    (kind) =>
      !models[kind] || available[kind].some((m) => m.uuid === models[kind]),
  );
  if (readOnly) return null;

  function changeOpen(next: boolean) {
    if (next) {
      setModels({});
      setScope('all');
    }
    setOpen(next);
  }

  return (
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7 @max-3xl/editor:size-9"
          aria-label={t('workflows.batchModels.title')}
          disabled={preview?.locked}
        >
          <Layers2 className="size-4" />
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t('workflows.batchModels.title')}</DialogTitle>
          <DialogDescription>
            {t('workflows.batchModels.description')}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          {kinds
            .filter((kind) => present.has(kind))
            .map((kind) => (
              <div key={kind} className="space-y-1">
                <div className="text-sm font-medium">{kind.toUpperCase()}</div>
                <ModelSelect
                  kind={kind}
                  value={models[kind] ?? ''}
                  onChange={(value) =>
                    setModels((old) => ({ ...old, [kind]: value }))
                  }
                />
              </div>
            ))}
          <fieldset className="space-y-1 text-sm">
            <legend>{t('workflows.batchModels.scope')}</legend>
            {(['all', 'empty'] as const).map((value) => (
              <label
                key={value}
                className="mr-4 inline-flex items-center gap-2"
              >
                <input
                  type="radio"
                  name="batch-model-scope"
                  checked={scope === value}
                  onChange={() => setScope(value)}
                />
                {t(`workflows.batchModels.${value}`)}
              </label>
            ))}
          </fieldset>
          <p className="text-sm">
            {t('workflows.batchModels.affected', { count: targets.length })}
          </p>
          <ul className="max-h-32 overflow-auto text-sm">
            {targets.map((step) => (
              <li key={step.id}>{step.name || step.id}</li>
            ))}
          </ul>
          <p className="text-xs text-muted-foreground">
            {t('workflows.batchModels.excluded')}
          </p>
          <details className="text-xs text-muted-foreground">
            <summary>
              {t('workflows.batchModels.skipped', { count: skipped.length })}
            </summary>
            <ul className="max-h-32 overflow-auto">
              {skipped.map((step) => {
                const kind = modelKind(step);
                const reason = !kind
                  ? 'unsupported'
                  : !models[kind]
                    ? 'unselected'
                    : scope === 'empty' && step.config.model_uuid
                      ? 'configured'
                      : 'unchanged';
                return (
                  <li key={step.id}>
                    {step.name || step.id}:{' '}
                    {t(`workflows.batchModels.${reason}`)}
                  </li>
                );
              })}
            </ul>
          </details>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            {t('workflows.batchModels.cancel')}
          </Button>
          <Button
            disabled={!valid || !targets.length || readOnly || preview?.locked}
            onClick={() => {
              setGraph((current) => applyBatchModels(current, models, scope));
              setOpen(false);
            }}
          >
            {t('workflows.batchModels.apply')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
