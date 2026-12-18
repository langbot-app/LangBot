import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  CircleAlert,
  CircleCheck,
  CircleStop,
  Forward,
  Loader2,
  RotateCcw,
  Send,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  ClearableInput,
  ClearableTextarea,
} from '@/components/ui/clearable-input';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { cn } from '@/lib/utils';
import { backendClient } from '@/app/infra/http';
import type {
  ApiRespWorkflowTest,
  WorkflowGraph,
  WorkflowTestAnswer,
  WorkflowTestMessage,
} from '@/app/infra/entities/api';
import { describeError } from '../lib/issues';
import { STANDARD_EVENTS } from '../lib/platform';
import { eventPatternLabel } from '@/app/home/components/event-patterns/event-pattern-groups';
import AgentEventDataEditor from '@/app/home/agents/components/AgentEventDataEditor';
import {
  createDebugEventData,
  parseDebugEventData,
} from '@/app/home/agents/components/debug-event-data';
import { OptionSelect } from './fields';
import TestQuestion from './TestQuestion';
import { useEditor } from './EditorContext';
import { startsOf, triggerOf, upstreamStarts } from '../lib/flow';
import { startColor } from '../lib/ports';
import { startIcon, useStepTitle } from './summary';

interface Turn {
  text: string;
  result?: ApiRespWorkflowTest;
  error?: string;
  /** What the tester answered to ask steps, after how many replies. */
  answers?: { after: number; text: string }[];
}

export default function TestRunPanel({
  workflowId,
  graph,
  onResult,
}: {
  workflowId: string;
  graph: WorkflowGraph;
  onResult: (result: ApiRespWorkflowTest | null) => void;
}) {
  const { t } = useTranslation();
  const { selected } = useEditor();
  const title = useStepTitle();
  const [turns, setTurns] = useState<Turn[]>([]);
  const [text, setText] = useState('');
  const [sessionType, setSessionType] = useState<'person' | 'group'>('person');
  const [running, setRunning] = useState(false);
  // What earlier messages of this test conversation remembered.
  const conversation = useRef<{
    session_id?: string;
    memory?: Record<string, Record<string, unknown>>;
    history?: WorkflowTestMessage[];
  }>({});
  const [live, setLive] = useState(false);
  const bottom = useRef<HTMLDivElement>(null);
  const starts = startsOf(graph);
  const [startId, setStartId] = useState('');
  const start = starts.find((step) => step.id === startId) ?? starts[0];
  const trigger = start && triggerOf(start);
  const kind = trigger?.type ?? 'message';
  // Follow the flow being edited.
  useEffect(() => {
    const flow = selected ? upstreamStarts(graph, selected) : [];
    if (flow.length && !flow.some((step) => step.id === startId))
      setStartId(flow[0].id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected]);

  const patterns =
    kind === 'event' ? ((trigger?.events as string[]) ?? []) : [];
  const events = [
    ...new Set(
      patterns.flatMap((pattern) =>
        pattern.includes('*')
          ? STANDARD_EVENTS.filter(
              (event) =>
                pattern === '*' || event.startsWith(pattern.slice(0, -1)),
            )
          : [pattern],
      ),
    ),
  ];
  const [eventType, setEventType] = useState('');
  const [eventText, setEventText] = useState('{}');
  const [payloadText, setPayloadText] = useState('{}');
  const currentEvent = events.includes(eventType)
    ? eventType
    : (events[0] ?? '');
  const pickEvent = (type: string) => {
    setEventType(type);
    setEventText(
      JSON.stringify(
        createDebugEventData(
          type,
          {
            user: t('agents.debugData.sampleUser'),
            message: t('agents.debugData.sampleMessage'),
            feedback: t('agents.debugData.sampleFeedback'),
          },
          true,
        ),
        null,
        2,
      ),
    );
  };
  useEffect(() => {
    if (currentEvent && currentEvent !== eventType) pickEvent(currentEvent);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentEvent]);
  const command = kind === 'command' ? `/${String(trigger?.name ?? '')}` : '';
  useEffect(() => {
    if (command) setText(`${command} `);
  }, [command, startId]);

  useEffect(() => {
    bottom.current?.scrollIntoView({ block: 'end' });
  }, [turns, running]);

  const chat = kind === 'message' || kind === 'command';
  const eventData = kind === 'event' ? parseDebugEventData(eventText) : null;
  const payload = kind === 'webhook' ? parseDebugEventData(payloadText) : null;
  const ready =
    !!start &&
    (chat
      ? Boolean(text.trim())
      : kind === 'event'
        ? Boolean(eventData && currentEvent)
        : kind === 'webhook'
          ? Boolean(payload)
          : true);

  const last = turns[turns.length - 1];
  const question =
    last?.result?.status === 'waiting' ? last.result.question : null;

  const settle = (result: ApiRespWorkflowTest) => {
    conversation.current = {
      session_id: result.session_id,
      memory: result.memory,
      history: result.history,
    };
    // The canvas shows the steps once the run is over.
    if (result.status !== 'waiting') onResult(result);
    setTurns((current) =>
      current.map((turn, index) =>
        index === current.length - 1 ? { ...turn, result } : turn,
      ),
    );
  };
  const fail = (error: unknown) => {
    const reason =
      (error as { msg?: string; message?: string })?.msg ??
      (error as Error)?.message ??
      String(error);
    setTurns((current) =>
      current.map((turn, index) =>
        index === current.length - 1 ? { ...turn, error: reason } : turn,
      ),
    );
  };

  const answer = async (
    reply: Omit<WorkflowTestAnswer, 'interaction_id'>,
    said: string,
  ) => {
    if (!question || running) return;
    setRunning(true);
    setTurns((current) =>
      current.map((turn, index) =>
        index === current.length - 1
          ? {
              ...turn,
              error: undefined,
              answers: [
                ...(turn.answers ?? []),
                { after: turn.result?.replies.length ?? 0, text: said },
              ],
            }
          : turn,
      ),
    );
    try {
      settle(
        await backendClient.testWorkflow(workflowId, {
          text: '',
          session_type: sessionType,
          answer: { ...reply, interaction_id: question.interaction_id },
        }),
      );
    } catch (error) {
      // Let the tester correct the answer and try again.
      setTurns((current) =>
        current.map((turn, index) =>
          index === current.length - 1
            ? { ...turn, answers: turn.answers?.slice(0, -1) }
            : turn,
        ),
      );
      fail(error);
    } finally {
      setRunning(false);
    }
  };

  const send = async () => {
    if (!ready || running || question) return;
    const message = chat ? text.trim() : '';
    if (chat) setText(command ? `${command} ` : '');
    setRunning(true);
    setTurns((current) => [
      ...current,
      {
        text:
          kind === 'event'
            ? eventPatternLabel(currentEvent, t)
            : message || title(start),
      },
    ]);
    try {
      const result = await backendClient.testWorkflow(workflowId, {
        text: message,
        session_type: sessionType,
        graph,
        // Like on a bot, a message naming a command runs that command.
        ...(kind === 'message' && message.startsWith('/')
          ? {}
          : { start: start.id }),
        ...(eventData
          ? { event: { type: currentEvent, data: eventData } }
          : {}),
        ...(payload ? { payload } : {}),
        ...conversation.current,
        simulate: !live,
        interactive: true,
      });
      settle(result);
    } catch (error) {
      fail(error);
    } finally {
      setRunning(false);
    }
  };

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="test-run">
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-3">
        {turns.length === 0 && (
          <p className="pt-10 text-center text-sm text-muted-foreground">
            {t('workflows.test.empty')}
          </p>
        )}
        {turns.map((turn, index) => {
          const result = turn.result;
          const steps = result?.steps ?? [];
          const duration = steps.reduce(
            (sum, step) => sum + (step.duration_ms ?? 0),
            0,
          );
          return (
            <div key={index} className="space-y-2">
              <div className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-primary px-3.5 py-2 text-sm whitespace-pre-wrap break-words text-primary-foreground">
                  {turn.text}
                </div>
              </div>
              {result?.replies.map((reply, replyIndex) => (
                <div key={replyIndex} className="space-y-2">
                  <div className="flex">
                    <div
                      data-testid="test-reply"
                      className="max-w-[85%] rounded-2xl rounded-tl-sm border bg-card px-3.5 py-2 text-sm whitespace-pre-wrap break-words"
                    >
                      {reply}
                    </div>
                  </div>
                  {turn.answers
                    ?.filter((item) => item.after === replyIndex + 1)
                    .map((item, answerIndex) => (
                      <div key={answerIndex} className="flex justify-end">
                        <div
                          data-testid="test-answer"
                          className="max-w-[85%] rounded-2xl rounded-tr-sm bg-primary px-3.5 py-2 text-sm whitespace-pre-wrap break-words text-primary-foreground"
                        >
                          {item.text}
                        </div>
                      </div>
                    ))}
                </div>
              ))}
              {result?.status === 'waiting' && result.question && (
                <div className="flex min-w-0">
                  <TestQuestion
                    key={result.question.interaction_id}
                    question={result.question}
                    busy={running}
                    onAnswer={(reply) => {
                      const asked = result.question!;
                      const said =
                        asked.kind === 'choice'
                          ? (asked.actions.find(
                              (action) => action.id === reply.action_id,
                            )?.label ?? '')
                          : asked.fields
                              .filter(
                                (field) =>
                                  reply.values?.[field.id] !== '' &&
                                  reply.values?.[field.id] !== undefined,
                              )
                              .map((field) => {
                                const value = reply.values?.[field.id];
                                return `${field.label}: ${
                                  typeof value === 'boolean'
                                    ? value
                                      ? '✓'
                                      : '✗'
                                    : String(value)
                                }`;
                              })
                              .join('\n');
                      void answer(reply, said || '-');
                    }}
                  />
                </div>
              )}
              {result?.handoff && (
                <p className="flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-300">
                  <Forward className="size-3.5" />
                  {t('workflows.test.handoff', {
                    name: result.handoff.name ?? result.handoff.target_uuid,
                  })}
                </p>
              )}
              {result && result.status !== 'waiting' && (
                <p
                  className={cn(
                    'flex items-start gap-1.5 text-xs',
                    result.status === 'failed'
                      ? 'text-destructive'
                      : 'text-muted-foreground',
                  )}
                >
                  {result.status === 'failed' ? (
                    <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
                  ) : result.status === 'cancelled' ? (
                    <CircleStop className="mt-0.5 size-3.5 shrink-0" />
                  ) : (
                    <CircleCheck className="mt-0.5 size-3.5 shrink-0 text-emerald-500" />
                  )}
                  <span className="break-all">
                    {result.status === 'failed'
                      ? describeError(result.error, graph, t) ||
                        t('workflows.test.failed')
                      : result.status === 'cancelled'
                        ? t('workflows.test.questionCancelled')
                        : t('workflows.test.summary', {
                            count: steps.length,
                            duration,
                          })}
                    {result.status === 'completed' &&
                      result.replies.length === 0 &&
                      !result.handoff &&
                      ` · ${t('workflows.test.noReply')}`}
                  </span>
                </p>
              )}
              {turn.error && (
                <p className="flex items-start gap-1.5 text-xs text-destructive">
                  <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
                  <span className="break-all">{turn.error}</span>
                </p>
              )}
            </div>
          );
        })}
        {running && (
          <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <Loader2 className="size-3.5 animate-spin" />
            {t('workflows.test.running')}
          </p>
        )}
        <div ref={bottom} />
      </div>
      <div className="flex max-h-[85%] shrink-0 flex-col gap-2 border-t p-3 @max-3xl/editor:p-2">
        <div className="flex items-center justify-between gap-2">
          {starts.length > 1 ? (
            <OptionSelect
              value={start?.id ?? ''}
              onChange={setStartId}
              ariaLabel={t('workflows.test.startFrom')}
              className="h-8 min-w-0 flex-1 text-xs"
              options={starts.map((step) => {
                const Icon = startIcon(step);
                return {
                  value: step.id,
                  label: title(step),
                  icon: (
                    <Icon
                      className="size-3.5"
                      style={{ color: startColor(graph, step.id) }}
                    />
                  ),
                };
              })}
            />
          ) : (
            <span className="truncate text-xs text-muted-foreground">
              {start && title(start)}
            </span>
          )}
          {turns.length > 0 && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 shrink-0 text-xs text-muted-foreground"
              onClick={() => {
                if (question)
                  // Stop the run that waits for an answer nobody will give.
                  void backendClient
                    .testWorkflow(workflowId, {
                      text: '',
                      session_type: sessionType,
                      answer: {
                        interaction_id: question.interaction_id,
                        cancel: true,
                      },
                    })
                    .catch(() => undefined);
                setTurns([]);
                conversation.current = {};
                onResult(null);
              }}
            >
              <RotateCcw className="size-3.5" />
              {t('workflows.test.clear')}
            </Button>
          )}
        </div>
        {chat && (
          <ToggleGroup
            type="single"
            size="sm"
            variant="outline"
            value={sessionType}
            onValueChange={(value) =>
              value && setSessionType(value as 'person' | 'group')
            }
          >
            <ToggleGroupItem value="person" className="px-3 text-xs">
              {t('workflows.test.person')}
            </ToggleGroupItem>
            <ToggleGroupItem value="group" className="px-3 text-xs">
              {t('workflows.test.group')}
            </ToggleGroupItem>
          </ToggleGroup>
        )}
        {kind === 'event' && (
          <div className="min-h-0 max-h-72 shrink space-y-2 overflow-y-auto">
            {events.length > 1 && (
              <OptionSelect
                value={currentEvent}
                onChange={pickEvent}
                ariaLabel={t('workflows.test.eventType')}
                options={events.map((event) => ({
                  value: event,
                  label: eventPatternLabel(event, t),
                }))}
              />
            )}
            <AgentEventDataEditor
              eventType={currentEvent}
              value={eventText}
              onChange={setEventText}
              processor
            />
          </div>
        )}
        {kind === 'webhook' && (
          <ClearableTextarea
            rows={5}
            spellCheck={false}
            className="font-mono text-xs"
            aria-label={t('workflows.outputs.payload')}
            value={payloadText}
            onChange={(event) => setPayloadText(event.target.value)}
          />
        )}
        {chat ? (
          <form
            className="flex gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              void send();
            }}
          >
            <ClearableInput
              value={text}
              onChange={(event) => setText(event.target.value)}
              placeholder={t('workflows.test.placeholder')}
              aria-label={t('workflows.test.placeholder')}
            />
            <Button
              type="submit"
              size="icon"
              disabled={running || !ready || !!question}
              aria-label={t('workflows.test.send')}
            >
              <Send className="size-4" />
            </Button>
          </form>
        ) : (
          <Button
            type="button"
            className="w-full shrink-0"
            disabled={running || !ready || !!question}
            onClick={() => void send()}
          >
            <Send className="size-4" />
            {t('workflows.test.sendEvent')}
          </Button>
        )}
        <Label className="flex items-center gap-2 text-xs font-normal text-muted-foreground">
          <Switch
            checked={live}
            onCheckedChange={setLive}
            aria-label={t('workflows.test.live')}
          />
          {t(live ? 'workflows.test.liveHint' : 'workflows.test.live')}
        </Label>
        <p className="text-xs text-muted-foreground @max-3xl/editor:hidden">
          {t('workflows.test.mockHint')}
        </p>
      </div>
    </div>
  );
}
