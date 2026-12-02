/** Lets pages hand something to the workspace assistant, and hear what it changed. */

const OPEN = 'langbot:assistant-open';
const STOP = 'langbot:assistant-stop';
const WORKFLOW_SAVED = 'langbot:workflow-saved';

/** Open the assistant with a request to finish and send. */
export function askAssistant(text: string) {
  window.dispatchEvent(new CustomEvent(OPEN, { detail: text }));
}

export function onAskAssistant(listener: (text: string) => void) {
  const handle = (event: Event) => listener((event as CustomEvent).detail);
  window.addEventListener(OPEN, handle);
  return () => window.removeEventListener(OPEN, handle);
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
