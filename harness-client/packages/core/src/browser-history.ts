import { conversationScopeKey, type AssociatedMessage, type Conversation, type ProcessorSelection } from './conversations.js';
import { newConversation, type ChatHistory } from './chat-history.js';

function result<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

type StoredConversation = Conversation & { scope: string };
type StoredMessage = AssociatedMessage & { scope: string };

/** Browser history keyed by scope on every read and write, including repeated conversation IDs. */
export class BrowserHistory implements ChatHistory {
  private constructor(private readonly db: IDBDatabase) {}

  static async open(name = 'langbot-harness-history'): Promise<BrowserHistory> {
    const request = indexedDB.open(name, 1);
    request.onupgradeneeded = () => {
      const db = request.result;
      db.createObjectStore('conversations', { keyPath: ['scope', 'id'] }).createIndex('byScope', 'scope');
      db.createObjectStore('messages', { keyPath: ['scope', 'conversationId', 'id'] })
        .createIndex('byConversation', ['scope', 'conversationId']);
    };
    const db = await result(request);
    db.onversionchange = () => db.close();
    return new BrowserHistory(db);
  }

  /** Read the previous desktop store without creating it on a fresh install. */
  static async openExisting(): Promise<BrowserHistory | undefined> {
    const request = indexedDB.open('langbot-harness-history', 1);
    let missing = false;
    request.onupgradeneeded = () => { missing = true; request.transaction!.abort(); };
    try {
      const db = await result(request);
      db.onversionchange = () => db.close();
      return new BrowserHistory(db);
    } catch (error) {
      if (missing && request.error?.name === 'AbortError') return undefined;
      throw error;
    }
  }

  close(): void { this.db.close(); }

  async create(selection: ProcessorSelection): Promise<Conversation> {
    const conversation = newConversation(selection);
    await this.write(['conversations'], async (tx) => {
      await result(tx.objectStore('conversations').add({ ...conversation, scope: conversationScopeKey(selection) }));
    });
    return conversation;
  }

  async list(selection: ProcessorSelection): Promise<Conversation[]> {
    const rows: StoredConversation[] = await result(this.db.transaction('conversations').objectStore('conversations')
      .index('byScope').getAll(conversationScopeKey(selection)));
    return rows.sort((a, b) => b.updatedAt - a.updatedAt).map(({ scope, ...row }) => row);
  }

  async messages(selection: ProcessorSelection, conversationId: string): Promise<AssociatedMessage[]> {
    const rows: StoredMessage[] = await result(this.db.transaction('messages').objectStore('messages')
      .index('byConversation').getAll(IDBKeyRange.only([conversationScopeKey(selection), conversationId])));
    return rows.sort((a, b) => a.createdAt - b.createdAt).map(({ scope, ...row }) => row);
  }

  async append(selection: ProcessorSelection, message: AssociatedMessage): Promise<boolean> {
    const scope = conversationScopeKey(selection);
    if (scope !== conversationScopeKey(message)) throw new Error('conversation_scope_mismatch');
    return this.write(['conversations', 'messages'], async (tx) => {
      const conversations = tx.objectStore('conversations');
      const messages = tx.objectStore('messages');
      const conversation: StoredConversation | undefined = await result(conversations.get([scope, message.conversationId]));
      if (!conversation) throw new Error('conversation_not_found');
      if (await result(messages.getKey([scope, message.conversationId, message.id])) !== undefined) return false;
      if (message.inReplyTo !== undefined) {
        const parent: StoredMessage | undefined = await result(messages.get([scope, message.conversationId, message.inReplyTo]));
        if (parent?.role !== 'user') throw new Error('reply_origin_not_found');
      }
      await result(messages.add({ ...message, scope }));
      await result(conversations.put({ ...conversation, updatedAt: Math.max(conversation.updatedAt, message.createdAt) }));
      return true;
    });
  }

  private async write<T>(stores: string[], operation: (tx: IDBTransaction) => Promise<T>): Promise<T> {
    const tx = this.db.transaction(stores, 'readwrite');
    const completed = new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onabort = () => reject(tx.error ?? new Error('history_transaction_aborted'));
    });
    const work = operation(tx).catch((error: unknown) => {
      try { tx.abort(); } catch { /* already aborted */ }
      throw error;
    });
    const [value] = await Promise.all([work, completed]);
    return value;
  }
}
