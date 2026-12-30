import { useEffect, useState } from 'react';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import { useSidebarData } from '../components/home-sidebar/SidebarDataContext';
import { hasMissingRunner } from './chat-readiness';

type BoundChat = {
  workspace: string;
  uuid: string;
  name: string;
  missingRunner: boolean;
};

/** Refresh the linked Chat after configuration changes, including assistant edits.
 * Only retain its display name and runner status, never its configuration. */
export function useBoundChat(chatId?: string) {
  const workspace = useCurrentWorkspace()?.workspace.uuid;
  const { pipelines } = useSidebarData();
  const [chat, setChat] = useState<BoundChat>();
  useEffect(() => {
    setChat(undefined);
    if (!workspace || !chatId) return;
    let active = true;
    backendClient
      .getAgent(chatId)
      .then(({ agent }) => {
        if (active && agent?.uuid === chatId && agent.kind === 'pipeline') {
          setChat({
            workspace,
            uuid: chatId,
            name: agent.name,
            missingRunner: hasMissingRunner(agent),
          });
        }
      })
      .catch(() => {
        // Optional diagnostics should never block access to the bot.
      });
    return () => {
      active = false;
    };
  }, [chatId, workspace, pipelines]);
  return chat && chat.workspace === workspace && chat.uuid === chatId
    ? chat
    : undefined;
}
