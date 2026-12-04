import { useCallback } from 'react';
import { systemInfo, userInfo } from '@/app/infra/http';
import { LANGBOT_MODELS_PROVIDER_REQUESTER } from '@/app/home/components/models-dialog/types';
import { defaultAgent, firstModel } from '../lib/agent';
import { useEditor } from './EditorContext';

/** The Agent a new step starts with. */
export function useDefaultAgent() {
  const { resources } = useEditor();
  return useCallback(
    () =>
      defaultAgent(
        resources.runners,
        firstModel(
          resources.models,
          LANGBOT_MODELS_PROVIDER_REQUESTER,
          !systemInfo.disable_models_service &&
            userInfo?.account_type === 'space',
        ),
      ),
    [resources],
  );
}
