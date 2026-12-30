import { useTranslation } from 'react-i18next';
import { Switch } from '@/components/ui/switch';
import { Button } from '@/components/ui/button';
import type { VectorIndexStatus } from '@/app/infra/entities/api';
import type { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';

export type VectorChoice = { enabled: boolean; model: string };

export function updatingIndex(state: VectorIndexStatus | null) {
  return state?.status === 'enabling' || state?.status === 'disabling';
}

export default function VectorIndexSettings({
  state,
  modelFields,
  choice,
  onChange,
  onRetry,
  loadFailed,
  onReload,
}: {
  state: VectorIndexStatus | null;
  choice: VectorChoice | null;
  modelFields: IDynamicFormItemSchema[];
  onChange: (choice: VectorChoice | null) => void;
  onRetry: (choice: VectorChoice) => void;
  loadFailed: boolean;
  onReload: () => void;
}) {
  const { t } = useTranslation();
  if (loadFailed)
    return (
      <div role="alert" className="flex items-center gap-2 text-sm">
        {t('knowledge.vectorIndex.loadFailed')}
        <Button type="button" size="sm" variant="outline" onClick={onReload}>
          {t('common.retry')}
        </Button>
      </div>
    );
  if (!state) return null;
  const running = updatingIndex(state);
  const checked = running
    ? Boolean(state.target_enabled)
    : (choice?.enabled ?? state.enabled);

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-4">
        <label htmlFor="kb-existing-vectors" className="text-sm font-medium">
          {t('knowledge.enableVectors')}
        </label>
        <Switch
          id="kb-existing-vectors"
          checked={checked}
          disabled={running}
          onCheckedChange={(enabled) =>
            onChange(
              enabled === state.enabled
                ? null
                : {
                    enabled,
                    model: enabled ? state.embedding_model_uuid || '' : '',
                  },
            )
          }
        />
      </div>
      {choice?.enabled && !state.enabled && (
        <div data-guide="knowledge-vector-model">
          <DynamicFormComponent
            itemConfigList={modelFields}
            initialValues={{ embedding_model_uuid: choice.model }}
            onSubmit={(values) => {
              const model =
                (values as { embedding_model_uuid?: string })
                  .embedding_model_uuid || '';
              if (model !== choice.model) onChange({ ...choice, model });
            }}
          />
        </div>
      )}
      {choice && (
        <p className="text-xs text-muted-foreground">
          {t(
            choice.enabled
              ? 'knowledge.vectorIndex.enableHint'
              : 'knowledge.vectorIndex.disableHint',
          )}
        </p>
      )}
      {running && (
        <div
          role="status"
          className="space-y-2 rounded-xl bg-muted p-3 text-sm text-muted-foreground"
        >
          <p>
            {state.status === 'enabling'
              ? t('knowledge.vectorIndex.building', {
                  done: state.processed,
                  total: state.total,
                })
              : t('knowledge.vectorIndex.removing')}
          </p>
          {state.status === 'enabling' && state.total > 0 && (
            <progress
              className="block h-1.5 w-full overflow-hidden rounded-full appearance-none bg-border accent-primary [&::-moz-progress-bar]:bg-primary [&::-webkit-progress-bar]:bg-border [&::-webkit-progress-value]:rounded-full [&::-webkit-progress-value]:bg-primary"
              value={state.processed}
              max={state.total}
              aria-label={t('knowledge.enableVectors')}
            />
          )}
        </div>
      )}
      {state.status === 'failed' && !choice && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-destructive/5 px-3 py-2 text-sm">
          <span role="alert" className="text-destructive">
            {t('knowledge.vectorIndex.failed')}
          </span>
          {state.target_enabled !== null && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() =>
                onRetry({
                  enabled: !!state.target_enabled,
                  model: state.embedding_model_uuid || '',
                })
              }
            >
              {t('common.retry')}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
