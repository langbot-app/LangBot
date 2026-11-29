import { invoke, isTauri } from '@tauri-apps/api/core';
import { BrowserHistory } from '@langbot-harness/core/browser-history';
import { newConversation, type ChatHistory } from '@langbot-harness/core/chat-history';
import { assertConversationScope, type AssociatedMessage, type Conversation, type ProcessorSelection } from '@langbot-harness/core/conversations';

type Request = { op: 'list' | 'import_needed' | 'finish_import' }
  | { op: 'create'; conversation: Conversation }
  | { op: 'messages'; conversationId: string }
  | { op: 'append'; message: AssociatedMessage }
  | { op: 'import_conversation'; conversation: Conversation; messages: AssociatedMessage[] };

class DesktopHistory implements ChatHistory {
  constructor(private readonly scope: ProcessorSelection) {}

  private run<T>(request: Request) {
    return invoke<T>('chat_history', { scope: this.scope, request });
  }

  async importExisting() {
    if (!await this.run<boolean>({ op: 'import_needed' })) return;
    const source = await BrowserHistory.openExisting();
    try {
      if (source) for (const conversation of await source.list(this.scope)) {
        const messages = await source.messages(this.scope, conversation.id);
        await this.run({ op: 'import_conversation', conversation, messages });
      }
      await this.run({ op: 'finish_import' });
    } finally {
      source?.close();
    }
  }

  async create(selection: ProcessorSelection) {
    assertConversationScope(this.scope, selection);
    return this.run<Conversation>({ op: 'create', conversation: newConversation(selection) });
  }

  async list(selection: ProcessorSelection) {
    assertConversationScope(this.scope, selection);
    return this.run<Conversation[]>({ op: 'list' });
  }

  async messages(selection: ProcessorSelection, conversationId: string) {
    assertConversationScope(this.scope, selection);
    return this.run<AssociatedMessage[]>({ op: 'messages', conversationId });
  }

  async append(selection: ProcessorSelection, message: AssociatedMessage) {
    assertConversationScope(this.scope, selection);
    // Browser structured clone allowed undefined content; keep it absent in SQLite JSON.
    return this.run<boolean>({ op: 'append', message });
  }

  close() { /* Native requests own their SQLite connections. */ }
}

export async function openChatHistory(scope: ProcessorSelection): Promise<ChatHistory> {
  if (!isTauri()) return BrowserHistory.open();
  const history = new DesktopHistory(scope);
  await history.importExisting();
  return history;
}
