import { ArrowUpRight, ChevronRight, ListChecks, QrCode } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import ReactMarkdown from 'react-markdown';
import rehypeHighlight from 'rehype-highlight';
import remarkGfm from 'remark-gfm';
import { Button } from '@/components/ui/button';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import AssistantFiles, { exportedFiles } from './AssistantFiles';
import AssistantToolResult, { PAGE_URL } from './AssistantToolResult';
import type { Message } from './types';
import styles from './workspace-assistant.module.css';

type Props = {
  messages: Message[];
  onOpen: (path: string) => void;
  onScan: (botId: string) => void;
  scanLoading: string | null;
};

function Markdown({
  content,
  onOpen,
  onScan,
  scanLoading,
}: Omit<Props, 'messages'> & { content: string }) {
  const { t } = useTranslation();
  return (
    <div className={`markdown-body ${styles.messageContent}`}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[rehypeHighlight]}
        components={{
          ul: ({ children }) => <ul className="list-disc">{children}</ul>,
          ol: ({ children }) => <ol className="list-decimal">{children}</ol>,
          img: () => null,
          a: ({ href, children }) => {
            const botId = href?.match(/\/home\/bots\?id=([a-f0-9-]+)/i)?.[1];
            const inside = href && PAGE_URL.test(href) ? href : null;
            return (
              <span className="my-0.5 inline-flex flex-wrap items-center gap-1.5 align-middle">
                <a
                  href={href}
                  target="_blank"
                  rel="noopener noreferrer"
                  onClick={(event) => {
                    if (!inside || event.metaKey || event.ctrlKey) return;
                    event.preventDefault();
                    onOpen(inside);
                  }}
                >
                  {children}
                </a>
                {botId && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-6 gap-1 px-2 text-xs font-normal"
                    disabled={scanLoading === botId}
                    onClick={() => onScan(botId)}
                  >
                    <QrCode className="size-3" />
                    {t(
                      scanLoading === botId
                        ? 'assistant.scanOpening'
                        : 'assistant.scanHere',
                    )}
                  </Button>
                )}
              </span>
            );
          },
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}

const failedStep = ({ tool }: Message) =>
  !!tool &&
  tool.name !== 'check_workflow' &&
  !!(tool.result as { error?: unknown } | null)?.error;

/** A page the assistant could not open by itself; the user can. */
function unopened(messages: Message[]) {
  const tool = messages.findLast(
    (message) =>
      message.tool?.name === 'open_page' ||
      message.tool?.name === 'start_workflow',
  )?.tool;
  const result = tool?.result as
    | { opened?: boolean; url?: string; name?: string; reason?: string }
    | null
    | undefined;
  return result?.opened === false && result.url && PAGE_URL.test(result.url)
    ? { url: result.url, name: result.name, reason: result.reason }
    : null;
}

/** What the assistant said in a turn; how it got there is folded away. */
export default function AssistantTurn({ messages, ...actions }: Props) {
  const { t } = useTranslation();
  const answer =
    messages.at(-1)?.role === 'assistant' ? messages.at(-1)! : undefined;
  const steps = answer ? messages.slice(0, -1) : messages;
  const tools = steps.filter((message) => message.role === 'tool');
  const failures = tools.filter(failedStep).length;
  const page = unopened(messages);
  const files = exportedFiles(messages);

  return (
    <>
      {steps.length > 0 && (
        <Collapsible className="group/steps">
          <CollapsibleTrigger asChild>
            <Button
              variant="ghost"
              size="sm"
              data-testid="assistant-steps"
              className="-ml-1.5 h-7 gap-1.5 px-1.5 text-xs font-normal text-muted-foreground has-[>svg]:px-1.5"
            >
              <ListChecks className="size-3.5" />
              {t('assistant.steps', { count: tools.length || steps.length })}
              {failures > 0 &&
                ` · ${t('assistant.stepsFailed', { count: failures })}`}
              <ChevronRight className="size-3.5 transition-transform group-data-[state=open]/steps:rotate-90" />
            </Button>
          </CollapsibleTrigger>
          <CollapsibleContent className="space-y-1 border-l pl-2">
            {steps.map((message, index) =>
              message.role === 'tool' ? (
                <AssistantToolResult
                  key={index}
                  tool={message.tool}
                  content={message.content}
                  onOpen={actions.onOpen}
                />
              ) : (
                <div key={index} className="px-1.5 opacity-80">
                  <Markdown content={message.content} {...actions} />
                </div>
              ),
            )}
          </CollapsibleContent>
        </Collapsible>
      )}
      {answer && <Markdown content={answer.content} {...actions} />}
      {files.length > 0 && <AssistantFiles files={files} />}
      {page && (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            className="max-w-full"
            onClick={() => actions.onOpen(page.url)}
          >
            <ArrowUpRight />
            <span className="truncate">
              {page.name
                ? t('assistant.openNamed', { name: page.name })
                : t('assistant.openResource')}
            </span>
          </Button>
          {page.reason === 'unsaved_changes' && (
            <span className="text-xs text-muted-foreground">
              {t('assistant.openUnsaved')}
            </span>
          )}
        </div>
      )}
    </>
  );
}
