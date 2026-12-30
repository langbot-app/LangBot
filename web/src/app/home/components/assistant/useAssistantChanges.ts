import { useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { backendClient } from '@/app/infra/http';
import { MODEL_CONFIGURATION_CHANGED } from '@/app/infra/http/modelConfigEvents';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import type { AssistantTool } from './AssistantToolResult';
import { announceWorkflowSaved } from './assistant-bridge';
import type { Conversation } from './types';

type List =
  'bots' | 'processors' | 'knowledge' | 'plugins' | 'mcp' | 'skills' | 'models';

/** Lists an operation may have changed; operations are named domain.verb. */
const CHANGES: [RegExp, List[]][] = [
  [
    /^(agent|pipeline|workflow)\.|^(create|configure)_pipeline$|^(save|start)_workflow$/,
    ['processors'],
  ],
  [/^onboarding\.scenario\.apply$/, ['bots', 'processors']],
  [/^bot\./, ['bots']],
  [/^knowledge\.|^create_knowledge_base$/, ['knowledge']],
  [/^plugin\./, ['plugins', 'processors']],
  [/^mcp\./, ['mcp']],
  [/^(skill|artifact)\./, ['skills']],
  [/^(model|provider)\./, ['models']],
];

const asRecord = (value: unknown) =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};

function operationOf(tool: AssistantTool) {
  return tool.name === 'workspace_call'
    ? String(tool.arguments.operation_id ?? '')
    : tool.name;
}

export function changedLists(tool: AssistantTool): List[] {
  const result = asRecord(tool.result);
  if (!tool.write || result.error || result.status === 'denied') return [];
  const operation = operationOf(tool);
  return CHANGES.filter(([pattern]) => pattern.test(operation)).flatMap(
    ([, lists]) => lists,
  );
}

function taskOf(tool: AssistantTool): number | null {
  const result = asRecord(tool.result);
  const id = asRecord(result.result).task_id ?? result.task_id;
  return typeof id === 'number' ? id : null;
}

/** Shows what the assistant changed: lists in the sidebar, editors, the page of something deleted. */
export function useAssistantChanges(conversation: Conversation | null) {
  const sidebar = useSidebarData();
  const navigate = useNavigate();
  const latest = useRef(sidebar);
  latest.current = sidebar;
  const seen = useRef<{ uuid?: string; count: number }>({ count: 0 });
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  useEffect(() => {
    if (!conversation) return;
    const tools = conversation.messages.flatMap((message) =>
      message.tool ? [message.tool] : [],
    );
    const previous = seen.current;
    seen.current = { uuid: conversation.uuid, count: tools.length };
    // Opening a conversation shows old changes; they are in the lists already.
    if (previous.uuid !== conversation.uuid) return;

    const refresh = (lists: Set<List>) => {
      const { current } = latest;
      if (lists.has('bots')) void current.refreshBots();
      if (lists.has('processors')) void current.refreshPipelines();
      if (lists.has('knowledge')) void current.refreshKnowledgeBases();
      if (lists.has('plugins')) void current.refreshPlugins();
      if (lists.has('mcp')) void current.refreshMCPServers();
      if (lists.has('skills')) void current.refreshSkills();
      if (lists.has('models'))
        window.dispatchEvent(new Event(MODEL_CONFIGURATION_CHANGED));
    };
    // Installing goes on after the call that started it.
    const follow = async (task: number, lists: Set<List>) => {
      for (let attempt = 0; alive.current && attempt < 90; attempt += 1) {
        await new Promise((resolve) => setTimeout(resolve, 2000));
        try {
          if ((await backendClient.getAsyncTask(task)).runtime.done) break;
        } catch {
          break;
        }
      }
      if (alive.current) refresh(lists);
    };

    const changed = new Set<List>();
    for (const tool of tools.slice(previous.count)) {
      const lists = changedLists(tool);
      if (!lists.length) continue;
      lists.forEach((list) => changed.add(list));
      const task = taskOf(tool);
      if (task !== null) void follow(task, new Set(lists));
      const operation = operationOf(tool);
      const args = asRecord(
        tool.name === 'workspace_call'
          ? tool.arguments.arguments
          : tool.arguments,
      );
      const workflow =
        tool.name === 'save_workflow'
          ? asRecord(tool.result).uuid
          : operation === 'workflow.update'
            ? args.workflow_uuid
            : null;
      if (typeof workflow === 'string') announceWorkflowSaved(workflow);
      if (operation.endsWith('.delete')) {
        const open = new URLSearchParams(window.location.search).get('id');
        if (open && Object.values(args).includes(open))
          navigate(window.location.pathname);
      }
    }
    if (changed.size) refresh(changed);
  }, [conversation, navigate]);
}
