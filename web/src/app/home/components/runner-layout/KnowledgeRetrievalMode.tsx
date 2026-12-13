import { Search } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { Control } from 'react-hook-form';
import { Button } from '@/components/ui/button';
import { SettingRow } from '@/app/home/components/setting-row/SettingRow';
import { hasBoundKnowledgeBases, KNOWLEDGE_MODE } from './knowledge-policy';
import { Watch } from './RunnerConfigLayout';

type RunnerValues = Record<string, unknown>;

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
  const title = t('pipelines.chatConfig.retrievalMode');
  const choices = {
    automatic: t('pipelines.chatConfig.retrievalMode_automatic'),
    agentic: t('pipelines.chatConfig.retrievalMode_agentic'),
  };

  return (
    <Watch<Record<string, RunnerValues>> control={control} name={configPath}>
      {(configs) => {
        const config = configs?.[runnerId];
        if (!hasBoundKnowledgeBases(config?.['knowledge-bases'])) return null;

        // Missing policy keeps the legacy plugin path until an explicit choice.
        const selected = config[KNOWLEDGE_MODE];
        const explicit = selected === 'automatic' || selected === 'agentic';
        return (
          <SettingRow
            id="knowledge-retrieval"
            icon={Search}
            title={title}
            summary={
              explicit
                ? choices[selected]
                : t('pipelines.chatConfig.retrievalInherited')
            }
          >
            <fieldset className="min-w-0 space-y-2">
              <legend className="sr-only">{title}</legend>
              <div className="flex flex-wrap gap-1 rounded-lg bg-muted p-1">
                {(['automatic', 'agentic'] as const).map((mode) => (
                  <Button
                    key={mode}
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-auto min-h-8 min-w-0 flex-1 basis-32 whitespace-normal aria-pressed:bg-background aria-pressed:shadow-sm"
                    aria-pressed={mode === selected}
                    onClick={() => write({ ...read(), [KNOWLEDGE_MODE]: mode })}
                  >
                    {choices[mode]}
                  </Button>
                ))}
              </div>
              <p className="text-xs leading-5 text-muted-foreground">
                {t(
                  !explicit
                    ? 'pipelines.chatConfig.retrievalCompatibility'
                    : selected === 'agentic'
                      ? 'pipelines.chatConfig.agenticHint'
                      : 'pipelines.chatConfig.automaticHint',
                )}
              </p>
            </fieldset>
          </SettingRow>
        );
      }}
    </Watch>
  );
}
