import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { createBoundChatTransport } from '@langbot-harness/core/bound-chat';
import type { ChatHistory } from '@langbot-harness/core/chat-history';
import { ChatSession } from '@langbot-harness/core/chat-session';
import type { AssociatedMessage, ChatAttachment, ChatContent, ProcessorSelection } from '@langbot-harness/core/conversations';
import type { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import type { BindingSession } from './binding-client';
import type { BoundInstance } from './registry';
import { ExecutionInspector } from './execution-inspector';
import { relayFor } from './relay-origin';
import { openChatHistory } from './chat-history';

type Props = { instance: BoundInstance; deviceKeys: BrowserDeviceKeys; session: BindingSession };

export function ProcessorChat(props: Props) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [directory, setDirectory] = useState<Awaited<ReturnType<BindingSession['listProcessors']>>>();
  const [selected, setSelected] = useState('');
  const [retry, setRetry] = useState(0);
  const [error, setError] = useState(false);
  const { session, instance } = props;
  useEffect(() => {
    const controller = new AbortController();
    void session.listProcessors(controller.signal).then(result => {
      if (!controller.signal.aborted) setDirectory(result);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [session, retry]);
  const processor = directory?.processors.find(item => item.id === selected);
  return <section className="card processor-chat">
    <div className="card-content">
      <label htmlFor="chat-processor">{t('processorLabel')}</label>
      <select id="chat-processor" value={selected} disabled={!directory?.processors.length} onChange={e => setSelected(e.target.value)}>
        <option value="">{t(error ? 'loadFailed' : !directory ? 'loadingOptions' : directory.processors.length ? 'chooseChatProcessor' : 'noChatProcessors')}</option>
        {directory?.processors.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select>
      {error && <button type="button" className="button secondary" onClick={() => { setError(false); setRetry(value => value + 1); }}>{t('retry')}</button>}
      {processor && directory && <Conversation key={processor.id} {...props} selection={{
        instanceId: instance.instance_uuid, accountUuid: directory.accountUuid, workspaceUuid: directory.workspaceUuid,
        processorUuid: processor.id, processorKind: 'agent',
      }} />}
    </div>
  </section>;
}

function Conversation({ instance, deviceKeys, session, selection }: Props & { selection: ProcessorSelection }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'registration' });
  const [messages, setMessages] = useState<AssociatedMessage[]>([]);
  const [inspected, setInspected] = useState<AssociatedMessage>();
  const [draft, setDraft] = useState('');
  const [ready, setReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [attachments, setAttachments] = useState<ChatAttachment[]>([]);
  const chat = useRef<ChatSession | undefined>(undefined);
  const { instanceId, workspaceUuid, accountUuid, processorUuid, processorKind } = selection;
  useLayoutEffect(() => {
    let alive = true;
    let history: ChatHistory | undefined;
    const scope = { instanceId, workspaceUuid, accountUuid, processorUuid, processorKind };
    const fail = () => { if (alive) { setError(true); setBusy(false); } };
    void (async () => {
      const device = instance.deviceKid && await deviceKeys.load(instance, instance.deviceKid);
      if (!device || device.deviceId !== instance.deviceId) throw new Error('device_missing');
      if (!alive) return;
      const db = await openChatHistory(scope);
      if (!alive) { db.close(); return; }
      history = db;
      const conversation = (await db.list(scope))[0] ?? await db.create(scope);
      const rows = await db.messages(scope, conversation.id);
      if (!alive) return;
      const transport = await createBoundChatTransport(instance, device, scope, async () => {
        if (!alive || session.workspaceId !== workspaceUuid) throw new Error('chat_workspace_changed');
        const token = await session.accessToken();
        if (!alive || session.workspaceId !== workspaceUuid) throw new Error('chat_workspace_changed');
        return token;
      }, relayFor(instance.base_url));
      if (!alive) { transport.close(); return; }
      chat.current = new ChatSession(conversation, db, transport, message => {
        if (!alive) return;
        setMessages(rows => [...rows, message]); setBusy(false);
      }, fail);
      setMessages(rows); setReady(true);
    })().catch(fail);
    return () => { alive = false; chat.current?.close(); chat.current = undefined; history?.close(); };
  }, [instance, deviceKeys, session, instanceId, workspaceUuid, accountUuid, processorUuid, processorKind]);

  async function send() {
    const selectedChat = chat.current;
    const text = draft.trim();
    if (!selectedChat || busy || (!text && !attachments.length)) return;
    const content: ChatContent = { text, ...(attachments.length ? { attachments } : {}) };
    const id = crypto.randomUUID();
    setBusy(true); setError(false); setDraft(''); setAttachments([]);
    setMessages(rows => [...rows, { ...selection, id, conversationId: '', content, role: 'user', createdAt: Date.now() }]);
    try { await selectedChat.send(content, id); }
    catch { if (chat.current === selectedChat) { setBusy(false); setError(true); } }
  }

  return <>
    <ol className="chat-transcript" aria-label={t('chatTranscript')} aria-live="polite">
      {messages.map(message => <li key={`${message.role}:${message.id}`}>
        <strong>{t(message.role === 'user' ? 'chatYou' : 'chatAgent')}</strong>
        <p>{typeof message.content === 'string' ? message.content : isChatContent(message.content) ? message.content.text : t('chatUnsupportedMessage')}</p>
        {isChatContent(message.content) && message.content.attachments?.map(file => <span className="attachment-chip" key={file.name}>{file.name}</span>)}
        {message.role === 'assistant' && message.execution && <button type="button" className="button secondary inspector-trigger"
          onClick={() => setInspected(message)}>{t('inspectExecution')}</button>}
      </li>)}
    </ol>
    <form className="chat-composer" onSubmit={e => { e.preventDefault(); void send(); }}>
      <label htmlFor="chat-message">{t('chatMessage')}</label>
      <textarea id="chat-message" rows={3} maxLength={8000} disabled={!ready} value={draft} onChange={e => setDraft(e.target.value)}
        onDragOver={e => e.preventDefault()} onDrop={e => { e.preventDefault(); void addFiles(e.dataTransfer.files, setAttachments); }} />
      <input id="chat-attachments" className="attachment-input" type="file" multiple disabled={!ready} onChange={e => { void addFiles(e.target.files, setAttachments); e.currentTarget.value = ''; }} />
      <label className="button secondary attachment-button" htmlFor="chat-attachments">{t('addAttachment')}</label>
      {!!attachments.length && <div className="attachment-preview" aria-label={t('attachmentPreview')}>
        {attachments.map((file, index) => <span className="attachment-chip" key={`${file.name}:${index}`}>{file.name}<button type="button" aria-label={t('removeAttachment', { name: file.name })} onClick={() => setAttachments(rows => rows.filter((_, i) => i !== index))}>×</button></span>)}
      </div>}
      {error && <p className="notice error" role="alert">{t('chatFailed')}</p>}
      <p className="muted">{t('chatAttachmentHint')}</p>
      <button type="submit" className="button" disabled={!ready || busy || (!draft.trim() && !attachments.length)}>{t(busy ? 'chatWaiting' : 'chatSend')}</button>
    </form>
    {inspected && <ExecutionInspector key={inspected.id} message={inspected} session={session} onClose={() => setInspected(undefined)} />}
  </>;
}

function isChatContent(value: unknown): value is ChatContent {
  return !!value && typeof value === 'object' && typeof (value as ChatContent).text === 'string';
}

async function addFiles(list: FileList | File[] | null, setAttachments: (update: (rows: ChatAttachment[]) => ChatAttachment[]) => void): Promise<void> {
  if (!list) return;
  const files = [...list];
  const accepted = files.filter(file => file.size <= 10 * 1024 * 1024);
  const values = await Promise.all(accepted.map(file => new Promise<ChatAttachment>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ name: file.name, mimeType: file.type || 'application/octet-stream', size: file.size, dataUrl: String(reader.result) });
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  })));
  setAttachments(rows => [...rows, ...values]);
}
