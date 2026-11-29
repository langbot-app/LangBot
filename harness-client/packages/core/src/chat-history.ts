import type { AssociatedMessage, Conversation, ProcessorSelection } from './conversations.js';

/** Local chat storage shared by browser and desktop sessions. */
export interface ChatHistory {
  create(selection: ProcessorSelection): Promise<Conversation>;
  list(selection: ProcessorSelection): Promise<Conversation[]>;
  messages(selection: ProcessorSelection, conversationId: string): Promise<AssociatedMessage[]>;
  append(selection: ProcessorSelection, message: AssociatedMessage): Promise<boolean>;
  close(): void;
}

export function newConversation(selection: ProcessorSelection): Conversation {
  const now = Date.now();
  return { ...selection, id: crypto.randomUUID(), createdAt: now, updatedAt: now };
}
