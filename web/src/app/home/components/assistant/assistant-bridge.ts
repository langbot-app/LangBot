import { getCurrentWorkspaceSnapshot } from '@/app/infra/http/currentWorkspaceStore';
import { userInfo } from '@/app/infra/http';

/** Lets pages hand something to the workspace assistant, and hear what it changed. */

const OPEN = 'langbot:assistant-open';
const STOP = 'langbot:assistant-stop';
const WORKFLOW_SAVED = 'langbot:workflow-saved';
// Stay in the same signed-in SPA session. Do not leave questions in browser storage.
let queued: { account: string; workspace: string; text: string } | undefined;

/** Open the assistant with a request to finish and send. */
export function askAssistant(text: string) {
  window.dispatchEvent(new CustomEvent(OPEN, { detail: text }));
}

export function onAskAssistant(listener: (text: string) => void) {
  const handle = (event: Event) => listener((event as CustomEvent).detail);
  window.addEventListener(OPEN, handle);
  return () => window.removeEventListener(OPEN, handle);
}

/**
 * Leave a request for the assistant on a page where it is not mounted yet
 * (the full-screen quick start): it opens with it once the workbench loads.
 */
export function queueAssistantRequest(text: string) {
  const account = userInfo?.account_uuid;
  const workspace = getCurrentWorkspaceSnapshot()?.workspace.uuid;
  queued = account && workspace ? { account, workspace, text } : undefined;
}

export function takeQueuedAssistantRequest(): string | null {
  const request = queued;
  queued = undefined;
  if (
    !request ||
    request.account !== userInfo?.account_uuid ||
    request.workspace !== getCurrentWorkspaceSnapshot()?.workspace.uuid
  )
    return null;
  return request.text;
}

/** Stop what the assistant is doing. */
export function stopAssistant() {
  window.dispatchEvent(new CustomEvent(STOP));
}

export function onStopAssistant(listener: () => void) {
  window.addEventListener(STOP, listener);
  return () => window.removeEventListener(STOP, listener);
}

export function announceWorkflowSaved(uuid: string) {
  window.dispatchEvent(new CustomEvent(WORKFLOW_SAVED, { detail: uuid }));
}

export function onWorkflowSaved(listener: (uuid: string) => void) {
  const handle = (event: Event) => listener((event as CustomEvent).detail);
  window.addEventListener(WORKFLOW_SAVED, handle);
  return () => window.removeEventListener(WORKFLOW_SAVED, handle);
}
