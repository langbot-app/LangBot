import { useEffect, useState } from 'react';
import { backendClient } from '@/app/infra/http';
import { useWorkspaceQuotaStatus } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { appendMessageRoutingTemplate } from './message-routing-template';

interface ReplyChoice {
  id: string;
  name: string;
}

/** Keep just labels and IDs. Personal onboarding Chats belong to their own bot. */
export function useDraftReplies(creating: boolean) {
  const [choices, setChoices] = useState<ReplyChoice[]>();
  const [failed, setFailed] = useState(false);
  const [attempt, retry] = useState(0);
  const [selected, select] = useState('');
  const [retained, setRetained] = useState<string>();
  const { pipelines: quota } = useWorkspaceQuotaStatus();
  const { refreshPipelines } = useSidebarData();
  useEffect(() => {
    if (!creating) return;
    let active = true;
    backendClient
      .getPipelines()
      .then(({ pipelines }) => {
        if (!active) return;
        setChoices(
          pipelines.flatMap((pipeline) => {
            const config = pipeline.config as
              { onboarding?: { owner_bot_uuid?: string } } | undefined;
            if (
              !pipeline.uuid ||
              config?.onboarding?.owner_bot_uuid ||
              ('kind' in pipeline && pipeline.kind !== 'pipeline')
            )
              return [];
            return [{ id: pipeline.uuid, name: pipeline.name }];
          }),
        );
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [creating, attempt]);

  // Sharing must be explicit even when the workspace has no room for a new Chat.
  const blocked = !choices || (!selected && quota.disabled);

  async function bindingsForDraft(name: string) {
    // For a first bot Core supplies the workspace default and both routes
    // in the bot request. A separate Chat is needed only if one already exists.
    if (!choices?.length) return [];
    let id = selected;
    if (!id) {
      const created = await backendClient.createPipeline({
        name,
        description: '',
        config: {},
      });
      id = created.uuid;
      // A later adapter failure must not create another Chat on retry.
      setChoices([...choices, { id, name }]);
      select(id);
      setRetained(name);
      void refreshPipelines();
    }
    return appendMessageRoutingTemplate([], {
      target_type: 'pipeline',
      target_uuid: id,
    });
  }
  return {
    choices,
    failed,
    selected,
    select,
    retained,
    blocked,
    quota,
    bindingsForDraft,
    reload: () => {
      setFailed(false);
      retry((n) => n + 1);
    },
  };
}
