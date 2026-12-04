import { hasUnsavedForms } from './unsaved-changes';

/** The page a message is sent from: ids only, the server looks up the rest. */
export interface CurrentPage {
  page:
    | 'dashboard'
    | 'bot'
    | 'processor'
    | 'knowledge_base'
    | 'extensions'
    | 'plugin'
    | 'mcp_server'
    | 'skill'
    | 'add_extension';
  id?: string;
  step?: string;
  creating?: boolean;
  unsaved?: boolean;
}

const PAGES: Record<string, CurrentPage['page']> = {
  '/home': 'dashboard',
  '/home/monitoring': 'dashboard',
  '/home/bots': 'bot',
  '/home/agents': 'processor',
  '/home/pipelines': 'processor',
  '/home/workflows': 'processor',
  '/home/knowledge': 'knowledge_base',
  '/home/extensions': 'extensions',
  '/home/mcp': 'mcp_server',
  '/home/skills': 'skill',
  '/home/add-extension': 'add_extension',
};
const WITHOUT_ID = new Set(['dashboard', 'extensions', 'add_extension']);

let step: { workflowId: string; id: string } | null = null;

/** The workflow editor says which step is selected. */
export function setSelectedStep(workflowId: string, id: string | null) {
  if (id) step = { workflowId, id };
  else if (step?.workflowId === workflowId) step = null;
}

export function currentPage(
  pathname = window.location.pathname,
  search = window.location.search,
): CurrentPage | null {
  let page = PAGES[pathname];
  if (!page) return null;
  const params = new URLSearchParams(search);
  const id = params.get('id');
  if (page === 'extensions' && id) page = 'plugin';
  const creating = id === 'new' || params.get('action') === 'create';
  const named = id && !creating && !WITHOUT_ID.has(page) ? id : undefined;
  return {
    page,
    ...(named ? { id: named } : {}),
    ...(creating ? { creating: true } : {}),
    ...(named && step?.workflowId === named ? { step: step.id } : {}),
    ...(hasUnsavedForms() ? { unsaved: true } : {}),
  };
}
