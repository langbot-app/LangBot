import type { BrowserHistory } from './browser-history.js';
import type { AssociatedMessage, Conversation } from './conversations.js';
import type { ReconnectingHarnessTransport } from './transport.js';

type PendingTurn = { id: string; sent: boolean; timer?: ReturnType<typeof setTimeout> };

/** Owns one active conversation. Create a new session on a context switch. */
export class ChatSession {
  private readonly conversation: Conversation;
  private readonly unsubscribe: () => void;
  private pending?: PendingTurn;
  private closed = false;

  constructor(conversation: Conversation, private readonly history: BrowserHistory,
    private readonly transport: ReconnectingHarnessTransport,
    onMessage: (message: AssociatedMessage) => void,
    private readonly onError: (error: unknown) => void,
    private readonly replyTimeoutMs = 120_000) {
    this.conversation = { ...conversation };
    this.unsubscribe = transport.onMessage((frame) => {
      void this.receive(frame).then((message) => {
        if (message && !this.closed) onMessage(message);
      }).catch((error: unknown) => { if (!this.closed) this.onError(error); });
    });
  }

  async send(content: unknown, id = crypto.randomUUID() as string): Promise<void> {
    if (this.closed) throw new Error('chat_session_closed');
    if (typeof content === 'string' && !content.trim()) throw new Error('chat_message_empty');
    if (this.pending) throw new Error('chat_reply_pending');
    const conversation = this.conversation;
    const pending: PendingTurn = { id, sent: false };
    this.pending = pending;
    try {
      const inserted = await this.history.append(conversation, {
        ...conversation, id, conversationId: conversation.id, role: 'user', content, createdAt: Date.now(),
      });
      if (!inserted) throw new Error('chat_message_id_exists');
      if (this.closed) throw new Error('chat_session_closed');
      pending.sent = true;
      await this.transport.send(conversation, conversation.id, id, content);
      if (this.pending === pending && pending.sent) {
        pending.timer = setTimeout(() => {
          this.finish(pending);
          if (!this.closed) this.onError(new Error('chat_reply_timeout'));
        }, this.replyTimeoutMs);
      }
    } catch (error) {
      this.finish(pending);
      throw error;
    }
  }

  close(): void {
    this.closed = true;
    if (this.pending) this.finish(this.pending);
    this.unsubscribe();
    this.transport.close();
  }

  private async receive(frame: unknown): Promise<AssociatedMessage | undefined> {
    const pending = this.pending;
    if (this.closed || !pending?.sent || typeof frame !== 'object' || !frame) return;
    const value = frame as Record<string, unknown>;
    const c = this.conversation;
    if (value.type === 'error') {
      this.finish(pending);
      throw new Error(typeof value.code === 'string' ? value.code : 'chat_request_failed');
    }
    if (value.type !== 'message' || value.role !== 'assistant' || value.final !== true
      || (value.workspace_uuid !== undefined && value.workspace_uuid !== c.workspaceUuid)
      || value.processor_uuid !== c.processorUuid || value.conversation_id !== c.id) return;
    if ((value.in_reply_to !== undefined && value.in_reply_to !== pending.id)
      || (value.message_id !== undefined && (typeof value.message_id !== 'string' || !value.message_id))) return;
    const messageId = typeof value.message_id === 'string' ? value.message_id : crypto.randomUUID();
    // This connection owns exactly one turn. Retire it before accepting a
    // later send so a delayed, uncorrelated adapter reply cannot cross turns.
    pending.sent = false;
    clearTimeout(pending.timer);
    this.transport.disconnect();
    const execution = value.execution as { source?: unknown; id?: unknown } | undefined;
    const message: AssociatedMessage = {
      instanceId: c.instanceId, accountUuid: c.accountUuid, workspaceUuid: c.workspaceUuid,
      processorUuid: c.processorUuid, id: messageId, conversationId: c.id,
      inReplyTo: pending.id, role: 'assistant', content: value.content, createdAt: Date.now(), final: true,
      ...(execution?.source === 'agent' && typeof execution.id === 'string' && execution.id.length > 0
        && execution.id.length <= 255 ? { execution: { source: 'agent', id: execution.id } } : {}),
    };
    try {
      return await this.history.append(c, message) ? message : undefined;
    } finally {
      if (this.pending === pending) this.pending = undefined;
    }
  }

  private finish(pending: PendingTurn): void {
    if (this.pending !== pending) return;
    clearTimeout(pending.timer);
    this.pending = undefined;
    this.transport.disconnect();
  }
}
