import { useTranslation } from 'react-i18next';
import type { Control } from 'react-hook-form';
import { Button } from '@/components/ui/button';
import { Watch } from './RunnerConfigLayout';

type RunnerValues = Record<string, unknown>;

const MODE = 'knowledge-retrieval-mode';

export function KnowledgeRetrievalMode({
  control,
  configPath,
  runnerId,
  read,
  write,
}: {
  control: Control<any>;
  configPath: string;
  runnerId: string;
  read: () => RunnerValues;
  write: (next: RunnerValues) => void;
}) {
  const { t } = useTranslation();
  return (
    <Watch<Record<string, RunnerValues>> control={control} name={configPath}>
      {(configs) => {
        const config = configs?.[runnerId];
        const bases = config?.['knowledge-bases'];
        if (!Array.isArray(bases) || !bases.length) return null;

        // A missing setting lets an existing AgenticRAG installation take over.
        // Only a deliberate choice should write an explicit mode to this Runner.
        const selected = config[MODE];
        const agentic = selected === 'agentic';
        return (
          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">
              {t('pipelines.chatConfig.retrievalMode')}
            </legend>
            <div className="flex flex-wrap gap-1 rounded-lg bg-muted p-1">
              {(['automatic', 'agentic'] as const).map((mode) => (
                <Button
                  key={mode}
                  type="button"
                  size="sm"
                  variant="ghost"
                  className="h-auto min-h-8 flex-1 whitespace-normal aria-pressed:bg-background aria-pressed:shadow-sm"
                  aria-pressed={mode === (agentic ? 'agentic' : 'automatic')}
                  onClick={() => write({ ...read(), [MODE]: mode })}
                >
                  {t(`pipelines.chatConfig.retrievalMode_${mode}`)}
                </Button>
              ))}
            </div>
            <p className="text-xs leading-5 text-muted-foreground">
              {t(
                agentic
                  ? 'pipelines.chatConfig.agenticHint'
                  : 'pipelines.chatConfig.automaticHint',
              )}
              {selected == null && (
                <span className="block">
                  {t('pipelines.chatConfig.retrievalCompatibility')}
                </span>
              )}
            </p>
          </fieldset>
        );
      }}
    </Watch>
  );
}
