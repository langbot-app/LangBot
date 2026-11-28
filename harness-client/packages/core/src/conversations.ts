/** Client-side identity and storage helpers for processor-scoped conversations. */

export type ProcessorKind = 'agent' | 'pipeline';

export interface ProcessorSelection {
  instanceId: string;
  accountUuid: string;
  workspaceUuid: string;
  processorUuid: string;
  processorKind: ProcessorKind;
}

type ConversationScope = Pick<ProcessorSelection, 'instanceId' | 'accountUuid' | 'workspaceUuid' | 'processorUuid'>;

export interface Conversation {
  id: string;
  instanceId: string;
  accountUuid: string;
  workspaceUuid: string;
  processorUuid: string;
  processorKind: ProcessorKind;
  createdAt: number;
  updatedAt: number;
}

export interface AssociatedMessage<T = unknown> {
  id: string;
  conversationId: string;
  instanceId: string;
  accountUuid: string;
  workspaceUuid: string;
  processorUuid: string;
  role: 'user' | 'assistant' | 'system';
  content: T;
  createdAt: number;
  /** Correlates streamed replies to the originating client message. */
  inReplyTo?: string;
  final?: boolean;
  execution?: { source: 'agent'; id: string };
}

export interface ChatAttachment {
  name: string;
  mimeType: string;
  size: number;
  dataUrl: string;
}

export interface ChatContent { text: string; attachments?: ChatAttachment[] }

export interface ConversationRepository {
  get(id: string): Promise<Conversation | undefined>;
  put(conversation: Conversation): Promise<void>;
  list(selection: ProcessorSelection): Promise<Conversation[]>;
  addMessage(message: AssociatedMessage): Promise<void>;
  listMessages(conversationId: string): Promise<AssociatedMessage[]>;
}

const required = (value: string, name: string) => {
  if (!value.trim()) throw new TypeError(`${name} must not be empty`);
};

/** Stable key with explicit tuple encoding; identifiers may contain separators. */
export function conversationScopeKey(selection: ConversationScope): string {
  required(selection.instanceId, 'instanceId');
  required(selection.accountUuid, 'accountUuid');
  required(selection.workspaceUuid, 'workspaceUuid');
  required(selection.processorUuid, 'processorUuid');
  return JSON.stringify([
    selection.instanceId,
    selection.accountUuid,
    selection.workspaceUuid,
    selection.processorUuid,
  ]);
}

export function assertConversationScope(conversation: ConversationScope, selection: ConversationScope): void {
  if (conversationScopeKey(conversation) !== conversationScopeKey(selection)) {
    throw new Error('conversation_scope_mismatch');
  }
}

/** A small reference implementation; production shells can persist this contract in SQLite/IndexedDB. */
export class MemoryConversationRepository implements ConversationRepository {
  private readonly conversations = new Map<string, Conversation>();
  private readonly messages = new Map<string, AssociatedMessage[]>();

  async get(id: string) { return this.conversations.get(id); }

  async put(conversation: Conversation) {
    required(conversation.id, 'conversation.id');
    conversationScopeKey(conversation);
    this.conversations.set(conversation.id, { ...conversation });
  }

  async list(selection: ProcessorSelection) {
    const scope = conversationScopeKey(selection);
    return [...this.conversations.values()]
      .filter((item) => conversationScopeKey(item) === scope)
      .sort((a, b) => b.updatedAt - a.updatedAt)
      .map((item) => ({ ...item }));
  }

  async addMessage(message: AssociatedMessage) {
    const conversation = this.conversations.get(message.conversationId);
    if (!conversation) throw new Error('conversation_not_found');
    assertConversationScope(conversation, message);
    const rows = this.messages.get(message.conversationId) ?? [];
    if (rows.some((row) => row.id === message.id)) return; // retry/idempotency
    rows.push({ ...message });
    this.messages.set(message.conversationId, rows);
    conversation.updatedAt = Math.max(conversation.updatedAt, message.createdAt);
  }

  async listMessages(conversationId: string) {
    return (this.messages.get(conversationId) ?? []).map((message) => ({ ...message }));
  }
}

/** Outgoing WS payload fields required to route a message and correlate its reply. */
export function makeMessageRequest(selection: ProcessorSelection, conversationId: string, messageId: string, content: unknown) {
  required(conversationId, 'conversationId');
  required(messageId, 'messageId');
  return {
    type: 'message' as const,
    processor_uuid: selection.processorUuid,
    processor_kind: selection.processorKind,
    workspace_uuid: selection.workspaceUuid,
    conversation_id: conversationId,
    message_id: messageId,
    content,
  };
}

/** Per-login selection; changing accounts/workspaces never leaks a prior processor choice. */
export class ProcessorSessionState {
  private readonly selections = new Map<string, ProcessorSelection>();

  select(selection: ProcessorSelection): void {
    conversationScopeKey(selection);
    if (selection.processorKind !== 'agent' && selection.processorKind !== 'pipeline') {
      throw new TypeError('processorKind must be agent or pipeline');
    }
    this.selections.set(JSON.stringify([
      selection.instanceId, selection.accountUuid, selection.workspaceUuid,
    ]), { ...selection });
  }

  current(instanceId: string, accountUuid: string, workspaceUuid: string): ProcessorSelection | undefined {
    const key = JSON.stringify([instanceId, accountUuid, workspaceUuid]);
    const value = this.selections.get(key);
    return value && { ...value };
  }

  clearAccount(instanceId: string, accountUuid: string): void {
    const prefix = JSON.stringify([instanceId, accountUuid]).slice(0, -1) + ',';
    for (const key of this.selections.keys()) if (key.startsWith(prefix)) this.selections.delete(key);
  }
}
