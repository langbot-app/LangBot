import { systemInfo, userInfo } from '@/app/infra/http';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '@/app/home/components/models-dialog/types';
import type { EditorResources } from '../editor/EditorContext';
import { firstModel } from '../lib/agent';
import type { TemplateModels } from '../lib/market';

/** The models a template gets when it is used here. */
export function templateModels(
  resources: Pick<EditorResources, 'models' | 'ttsModels' | 'asrModels'>,
): TemplateModels {
  return {
    llm: firstModel(
      resources.models,
      LANGBOT_MODELS_PROVIDER_REQUESTER,
      !systemInfo.disable_models_service && userInfo?.account_type === 'space',
    ),
    tts: resources.ttsModels[0]?.uuid,
    asr: resources.asrModels[0]?.uuid,
  };
}
