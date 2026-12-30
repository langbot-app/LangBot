import type { LLMModel } from '@/app/infra/entities/api';
import { systemInfo, userInfo } from '@/app/infra/http';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '../models-dialog/types';

/** The models the workspace assistant can run on: tool calling, and LangBot Models only for a signed-in Space account. */
export function usableAssistantModels<T extends LLMModel>(models: T[]): T[] {
  return models.filter(
    (model) =>
      !!model.uuid?.trim() &&
      model.abilities?.includes('func_call') &&
      (model.provider?.requester !== LANGBOT_MODELS_PROVIDER_REQUESTER ||
        (userInfo?.account_type === 'space' &&
          !systemInfo.disable_models_service)),
  );
}
