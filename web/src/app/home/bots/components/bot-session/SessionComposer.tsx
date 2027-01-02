import { useRef, useState } from 'react';
import { Send } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { httpClient } from '@/app/infra/http/HttpClient';
import ProactiveNotice from '@/app/home/components/proactive/ProactiveNotice';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { parseGroupMemberSessionId } from './session-scope';

export default function SessionComposer({
  botId,
  sessionId,
  adapter,
  onSent,
}: {
  botId: string;
  sessionId: string;
  adapter?: string;
  onSent: () => void;
}) {
  const { t } = useTranslation();
  const [text, setText] = useState('');
  const [sending, setSending] = useState(false);
  const input = useRef<HTMLTextAreaElement>(null);
  const group =
    parseGroupMemberSessionId(sessionId)?.groupId ??
    /^group_(.+)$/i.exec(sessionId)?.[1];
  const id = group ?? /^person_(.+)$/i.exec(sessionId)?.[1];
  if (!id || id !== id.trim()) return null;
  const target = group
    ? t('sessionSelector.groupTitle', { id })
    : t('sessionSelector.personTitle', { id });

  async function send() {
    if (sending || !text.trim()) return;
    setSending(true);
    try {
      await httpClient.sendSessionMessage(botId, sessionId, text);
      if (!input.current) return;
      setText('');
      toast.success(t('bots.sessionMonitor.sent', { target }));
      onSent();
    } catch {
      if (input.current)
        toast.error(t('bots.sessionMonitor.sendError', { target }));
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="shrink-0 space-y-2 border-t p-3">
      <ProactiveNotice adapter={adapter} />
      <label
        className="block break-all text-xs text-muted-foreground"
        htmlFor="session-message"
      >
        {t('bots.sessionMonitor.sendTo', { target })}
      </label>
      <div className="flex items-end gap-2">
        <Textarea
          id="session-message"
          ref={input}
          className="min-h-10 max-h-32 resize-none"
          rows={2}
          value={text}
          readOnly={sending}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (
              event.key !== 'Enter' ||
              event.shiftKey ||
              event.nativeEvent.isComposing ||
              event.keyCode === 229
            )
              return;
            event.preventDefault();
            if (!event.repeat) void send();
          }}
        />
        <Button type="button" disabled={sending || !text.trim()} onClick={send}>
          <Send className="size-4" />
          {t('bots.sessionMonitor.sendText')}
        </Button>
      </div>
    </div>
  );
}
