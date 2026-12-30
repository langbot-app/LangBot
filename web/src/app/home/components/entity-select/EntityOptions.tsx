import {
  Bot,
  BrainCircuit,
  Eye,
  Puzzle,
  SquareTerminal,
  Waypoints,
  Workflow,
  Wrench,
  type LucideIcon,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { backendClient } from '@/app/infra/http';
import type {
  Agent,
  KnowledgeBase,
  LangBotModelAvailabilityItem,
  ReasoningCapabilities,
} from '@/app/infra/entities/api';
import LangBotModelMetadata from '@/app/home/components/model-availability/LangBotModelMetadata';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '@/app/home/components/models-dialog/types';
import { hasModelReasoningAbility } from '@/app/home/components/reasoning/model-reasoning';

/** How entities look in every selector: their icon next to their name. */

export function BotOption({
  bot,
}: {
  bot: { name: string; adapter?: string };
}) {
  return (
    <span className="flex min-w-0 items-center gap-2">
      {bot.adapter && (
        <img
          src={backendClient.getAdapterIconURL(bot.adapter)}
          alt=""
          className="size-4 shrink-0 rounded-sm object-contain"
        />
      )}
      <span className="min-w-0 whitespace-normal wrap-anywhere">
        {bot.name}
      </span>
    </span>
  );
}

export function KnowledgeBaseOption({
  base,
}: {
  base: Pick<KnowledgeBase, 'name' | 'emoji'>;
}) {
  return (
    <span className="flex min-w-0 items-center gap-2">
      {base.emoji && <span className="shrink-0 text-sm">{base.emoji}</span>}
      <span className="min-w-0 whitespace-normal wrap-anywhere">
        {base.name}
      </span>
    </span>
  );
}

export function ModelProviderIcon({ requester }: { requester?: string }) {
  if (!requester) return null;
  return (
    <img
      src={backendClient.getProviderRequesterIconURL(requester)}
      alt=""
      className="size-4 shrink-0 rounded-sm object-contain"
    />
  );
}

export interface ModelOptionData {
  uuid: string;
  name: string;
  abilities?: string[];
  reasoning_capabilities?: ReasoningCapabilities;
  provider?: { requester?: string };
}

export function ModelOption({
  model,
  metadata,
  loaded,
  icon = false,
}: {
  model: ModelOptionData;
  metadata: Record<string, LangBotModelAvailabilityItem>;
  loaded: boolean;
  /** Show the provider's icon, for lists without provider headings. */
  icon?: boolean;
}) {
  const { t } = useTranslation();
  const vision = model.abilities?.includes('vision');
  const tools = model.abilities?.includes('func_call');
  const reasoning = hasModelReasoningAbility(model);
  return (
    <span className="flex w-full min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-left leading-5">
      <span className="inline-flex min-w-0 max-w-full items-center gap-1.5">
        {icon && <ModelProviderIcon requester={model.provider?.requester} />}
        <span
          data-model-name=""
          className="min-w-0 whitespace-normal wrap-anywhere"
        >
          {model.name}
        </span>
      </span>
      {(vision || tools || reasoning) && (
        <span
          data-model-abilities=""
          className="inline-flex shrink-0 items-center gap-1 text-muted-foreground @max-xs/model:hidden"
        >
          {vision && (
            <Eye className="size-3.5" aria-label={t('models.visionAbility')} />
          )}
          {tools && (
            <Wrench
              className="size-3.5"
              aria-label={t('models.functionCallAbility')}
            />
          )}
          {reasoning && (
            <BrainCircuit
              className="size-3.5"
              aria-label={t('models.reasoningAbility')}
            />
          )}
        </span>
      )}
      {model.provider?.requester === LANGBOT_MODELS_PROVIDER_REQUESTER && (
        <LangBotModelMetadata
          metadata={metadata[model.uuid] ?? metadata[model.name]}
          loaded={loaded}
          compact
        />
      )}
    </span>
  );
}

export type ProcessorKind = Agent['kind'] | 'workflow';

const PROCESSOR_ICONS: Partial<Record<string, LucideIcon>> = {
  agent: Bot,
  pipeline: Workflow,
  event_processor: Puzzle,
  command_processor: SquareTerminal,
  workflow: Waypoints,
};

export function ProcessorOption({
  kind,
  emoji,
  name,
}: {
  kind?: ProcessorKind;
  emoji?: string | null;
  name: string;
}) {
  const Icon = PROCESSOR_ICONS[kind ?? 'agent'] ?? Bot;
  return (
    <span className="flex min-w-0 items-center gap-2">
      <Icon className="size-3.5 shrink-0 text-muted-foreground" />
      {emoji && <span className="shrink-0">{emoji}</span>}
      <span className="truncate">{name}</span>
    </span>
  );
}
