/** Lets pages hand something to the workspace assistant, and hear what it changed. */

const OPEN = 'langbot:assistant-open';
const STOP = 'langbot:assistant-stop';
const WORKFLOW_SAVED = 'langbot:workflow-saved';
const QUEUED = 'langbot-assistant-queued-request';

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
  try {
    sessionStorage.setItem(QUEUED, text);
  } catch {
    // Without storage the workbench simply opens without it.
  }
}

export function takeQueuedAssistantRequest(): string | null {
  try {
    const text = sessionStorage.getItem(QUEUED);
    if (text !== null) sessionStorage.removeItem(QUEUED);
    return text;
  } catch {
    return null;
  }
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
