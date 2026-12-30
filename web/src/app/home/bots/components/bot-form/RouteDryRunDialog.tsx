import { groupReplySummary, resolveRoutePolicy } from './message-policy';
import { useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Play,
  XCircle,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Alert, AlertDescription } from '@/components/ui/alert';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import type {
  Agent,
  MessagePolicy,
  EventBinding,
  BotRouteDryRunResult,
  BotRouteDryRunTarget,
} from '@/app/infra/entities/api';
import { backendClient } from '@/app/infra/http';
import {
  groupEventPatterns,
  eventGroupLabel,
  eventPatternLabel as eventLabel,
} from '@/app/home/components/event-patterns/event-pattern-groups';
import EventSelectOptionContent from '@/app/home/components/event-patterns/EventSelectOptionContent';
import { eventDescription, localizedFailureReason } from './route-labels';
import { orderedRoutes } from './route-order';

function targetLabel(agent: Agent) {
  return `${agent.emoji ? `${agent.emoji} ` : ''}${agent.name}`;
}

function targetTypeLabel(
  type: BotRouteDryRunTarget['target_type'] | undefined,
  t: TFunction,
) {
  if (type === 'plugin_command') return t('bots.targetCommand');
  if (type === 'pipeline') return t('bots.targetPipeline');
  if (type === 'workflow') return t('workflows.title');
  if (type === 'discard') return t('bots.targetDiscard');
  return t('bots.targetAgent');
}

function diagnosticDetailLabel(
  detail: Record<string, unknown>,
  fallbackIndex: number,
  t: TFunction,
) {
  const order =
    typeof detail.binding_index === 'number'
      ? detail.binding_index
      : typeof detail.order === 'number'
        ? detail.order
        : fallbackIndex;
  if (detail.step === 'message_policy') {
    if (detail.group_rules === 'bypassed_by_command') {
      return t('bots.dryRunGroupRulesBypassed');
    }
    return localizedFailureReason(
      'message_policy',
      typeof detail.reason === 'string' ? detail.reason : null,
      t,
    );
  }
  const route = t('bots.dryRunRuleIndex', { index: order + 1 });
  if (detail.selected) {
    return t('bots.dryRunDiagnosticSelected', { route });
  }
  const failureCode =
    typeof detail.failure_code === 'string' ? detail.failure_code : null;
  const reason = localizedFailureReason(
    failureCode,
    typeof detail.reason === 'string' ? detail.reason : null,
    t,
  );
  if (detail.matched) {
    return t('bots.dryRunDiagnosticMatched', { route, reason });
  }
  return t('bots.dryRunDiagnosticSkipped', { route, reason });
}

function samplePayloadForEvent(eventType: string): Record<string, unknown> {
  if (eventType === 'message.received') {
    return {
      message_text: 'Hello',
      chat_type: 'person',
      chat_id: 'test-user',
      user_id: 'test-user',
    };
  }
  if (eventType === 'group.member_joined') {
    return {
      group_id: 'test-group',
      group_name: 'Test Group',
      user_id: 'test-user',
      user_name: 'Test User',
    };
  }
  if (eventType === 'group.member_left') {
    return {
      group_id: 'test-group',
      group_name: 'Test Group',
      user_id: 'test-user',
      user_name: 'Test User',
      is_kicked: false,
    };
  }
  if (eventType === 'platform.specific') {
    return { action: 'test', data: {} };
  }
  return {};
}

export function RouteDryRunDialog({
  botId,
  bindings,
  eventOptions,
  agentOptions = [],
  saved = false,
  botPolicy,
  resolveName,
  initialGroupId,
}: {
  botId?: string;
  bindings: EventBinding[];
  eventOptions: string[];
  agentOptions?: Agent[];
  saved?: boolean;
  botPolicy?: MessagePolicy;
  initialGroupId?: string;
  resolveName?: (id: string) => string | undefined;
}) {
  const { t } = useTranslation();
  const firstEvent = eventOptions.includes('message.received')
    ? 'message.received'
    : (eventOptions[0] ?? 'message.received');
  const [open, setOpen] = useState(false);
  const [eventType, setEventType] = useState(firstEvent);
  const [advancedPayloadOpen, setAdvancedPayloadOpen] = useState(false);
  const [payloadText, setPayloadText] = useState('');
  const [message, setMessage] = useState('');
  const [chatType, setChatType] = useState('person');
  const [chatId, setChatId] = useState('');
  const [isRunning, setIsRunning] = useState(false);
  const [payloadError, setPayloadError] = useState<string | null>(null);
  const [runError, setRunError] = useState<string | null>(null);
  const [result, setResult] = useState<BotRouteDryRunResult | null>(null);
  const latest = useRef(0);
  const listId = useId();
  const isMessage = eventType === 'message.received';
  const filters = bindings
    .filter(
      (b) => b.enabled !== false && b.event_pattern === 'message.received',
    )
    .flatMap((b) => b.filters ?? []);
  const chatIds = Array.from(
    new Set(
      filters
        .filter((f) => f.field === 'chat_id' && (f.operator ?? 'eq') === 'eq')
        .map((f) => String(f.value)),
    ),
  );
  const samples = Array.from(
    new Set(
      filters
        .filter(
          (f) =>
            f.field === 'message_text' &&
            ['contains', 'starts_with', 'eq'].includes(
              String(f.operator ?? 'eq'),
            ) &&
            typeof f.value === 'string' &&
            f.value.trim(),
        )
        .map((f) => String(f.value)),
    ),
  ).slice(0, 5);
  function clearResult() {
    latest.current++;
    setIsRunning(false);
    setPayloadError(null);
    setRunError(null);
    setResult(null);
  }
  function reset(type: string) {
    clearResult();
    setEventType(type);
    // Avoid preselecting a higher-priority keyword when checking a specific group.
    setMessage(initialGroupId ? 'Hello' : samples[0] || 'Hello');
    setChatType(initialGroupId ? 'group' : 'person');
    setChatId(initialGroupId ?? '');
    setAdvancedPayloadOpen(false);
    setPayloadText('');
  }
  function sample() {
    if (!isMessage) return samplePayloadForEvent(eventType);
    return {
      ...samplePayloadForEvent(eventType),
      message_text: message,
      chat_type: chatType === 'person' ? 'person' : 'group',
      chat_id:
        chatId.trim() || (chatType === 'person' ? 'test-user' : 'test-group'),
      is_at_bot: chatType === 'mention',
    };
  }
  function togglePayload() {
    clearResult();
    if (!advancedPayloadOpen && !payloadText)
      setPayloadText(JSON.stringify(sample(), null, 2));
    setAdvancedPayloadOpen(!advancedPayloadOpen);
  }

  function resolveTargetName(resultTarget?: BotRouteDryRunResult['target']) {
    if (!resultTarget) return '';
    if (resultTarget.target_name) return resultTarget.target_name;
    if (resultTarget.target_type === 'discard') return '';
    const agent = agentOptions.find((a) => a.uuid === resultTarget.target_uuid);
    return agent
      ? targetLabel(agent)
      : (resolveName?.(resultTarget.target_uuid ?? '') ?? '');
  }

  function parsePayload(): Record<string, unknown> | null {
    setPayloadError(null);
    let payload: Record<string, unknown> = {};
    if (payloadText.trim()) {
      try {
        const parsed = JSON.parse(payloadText);
        if (
          parsed === null ||
          typeof parsed !== 'object' ||
          Array.isArray(parsed)
        ) {
          setPayloadError(t('bots.dryRunPayloadObjectError'));
          return null;
        }
        payload = parsed as Record<string, unknown>;
      } catch {
        setPayloadError(t('bots.dryRunPayloadJsonError'));
        return null;
      }
    }
    return payload;
  }

  async function runDryRun() {
    setRunError(null);
    setResult(null);

    const request = ++latest.current;
    const payload = advancedPayloadOpen ? parsePayload() : sample();
    if (payload === null) return;

    if (!botId) {
      setRunError(t('bots.dryRunNeedsSavedBot'));
      return;
    }

    setIsRunning(true);
    try {
      const dryRunResult = await backendClient.dryRunBotEventRoute(botId, {
        event_type: eventType,
        payload,
        event_bindings: saved ? undefined : bindings,
      });
      if (request !== latest.current) return;
      setResult({
        ...dryRunResult,
        diagnostic_steps: dryRunResult.diagnostic_steps ?? [],
      });
    } catch (error) {
      if (request !== latest.current) return;
      const err = error as { msg?: string };
      setRunError(err.msg || t('bots.dryRunFailed'));
    } finally {
      if (request === latest.current) setIsRunning(false);
    }
  }

  const order = result && saved ? orderedRoutes(bindings, true) : [];
  function rank(index?: number | null, id?: string | null) {
    if (!saved) return index;
    const position = order.findIndex((r) =>
      id ? r.binding.id === id : r.index === index,
    );
    return position < 0 ? index : position;
  }
  const position = rank(
    result?.matched_binding_index,
    result?.matched_binding_id,
  );
  const selected =
    position != null
      ? saved
        ? order[position]?.binding
        : bindings[position]
      : undefined;
  const target = result?.target ?? selected;
  const targetName = resolveTargetName(target);
  const group =
    result?.failure_code === 'message_policy' &&
    result.reason?.includes('group-respond-rules')
      ? resolveRoutePolicy(botPolicy, selected?.policy).trigger?.[
          'group-respond-rules'
        ]
      : undefined;
  const simulate = saved && firstEvent === 'message.received';
  return (
    <Dialog
      open={open}
      onOpenChange={(value) => {
        reset(firstEvent);
        setOpen(value);
      }}
    >
      <DialogTrigger asChild>
        <Button
          type="button"
          variant={saved ? 'outline' : 'ghost'}
          size="sm"
          className={saved ? '' : 'h-8 px-2 text-xs'}
        >
          <Play className="size-3.5" />
          {t(simulate ? 'botBindings.simulate' : 'bots.testRoute')}
        </Button>
      </DialogTrigger>
      <DialogContent className="grid-rows-[auto_minmax(0,1fr)_auto] max-h-[90dvh] gap-3 p-4 sm:max-w-lg sm:p-5">
        <DialogHeader>
          <DialogTitle>
            {t(simulate ? 'botBindings.simulate' : 'bots.dryRunTitle')}
          </DialogTitle>
          <DialogDescription>
            {t(saved ? 'botBindings.simulateHint' : 'bots.dryRunDescription')}
          </DialogDescription>
        </DialogHeader>

        <div className="min-h-0 space-y-3 overflow-y-auto overscroll-contain p-1 -mx-1">
          <div className="space-y-2">
            <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
              <div className="min-w-0 flex-1 space-y-1.5">
                <label className="text-sm font-medium">
                  {t('bots.dryRunEventType')}
                </label>
                <Select value={eventType} onValueChange={reset}>
                  <SelectTrigger
                    className="h-auto min-h-9 w-full"
                    aria-label={t('bots.dryRunEventType')}
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent className="w-[var(--radix-select-trigger-width)] max-w-[calc(100vw-2rem)]">
                    {groupEventPatterns(eventOptions).map((group) => (
                      <SelectGroup key={group.namespace}>
                        <SelectLabel>
                          {eventGroupLabel(group.namespace, t)}
                        </SelectLabel>
                        {group.patterns.map((event) => (
                          <SelectItem
                            key={event}
                            value={event}
                            description={eventDescription(event, t)}
                            className="py-2"
                          >
                            <EventSelectOptionContent
                              event={event}
                              label={eventLabel(event, t)}
                            />
                          </SelectItem>
                        ))}
                      </SelectGroup>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-9 shrink-0 self-start px-2 text-xs text-muted-foreground sm:self-auto"
                onClick={togglePayload}
                aria-expanded={advancedPayloadOpen}
              >
                {advancedPayloadOpen ? (
                  <ChevronDown className="h-3.5 w-3.5" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" />
                )}
                {advancedPayloadOpen
                  ? t('bots.dryRunHidePayload')
                  : t('bots.dryRunEditPayload')}
              </Button>
            </div>
            {isMessage && !advancedPayloadOpen && (
              <div className="space-y-2">
                <div className="flex flex-wrap items-end gap-2">
                  <Select
                    value={chatType}
                    onValueChange={(value) => {
                      clearResult();
                      setPayloadText('');
                      setChatType(value);
                    }}
                  >
                    <SelectTrigger
                      aria-label={t('bots.filterChatType')}
                      className="h-9 max-w-full"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="person">
                        {t('bots.sessionTypePerson')}
                      </SelectItem>
                      <SelectItem value="group">
                        {t('bots.sessionTypeGroup')}
                      </SelectItem>
                      <SelectItem value="mention">
                        {t('bots.sessionTypeGroup')} ·{' '}
                        {t('botBindings.mentioned')}
                      </SelectItem>
                    </SelectContent>
                  </Select>
                  <Input
                    aria-label={t('bots.filterMessageText')}
                    className="h-9 min-w-0 flex-1 basis-40"
                    placeholder={t('bots.ruleValueMessagePlaceholder')}
                    value={message}
                    onChange={(e) => {
                      clearResult();
                      setPayloadText('');
                      setMessage(e.target.value);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        if (!isRunning) void runDryRun();
                      }
                    }}
                  />
                </div>
                {samples.length > 0 && (
                  <div className="flex flex-wrap gap-1">
                    {samples.map((value) => (
                      <button
                        key={value}
                        type="button"
                        onClick={() => {
                          clearResult();
                          setPayloadText('');
                          setMessage(value);
                        }}
                        className="max-w-full truncate rounded-lg bg-muted px-2 py-1 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-ring aria-pressed:bg-(--lb-selection) aria-pressed:text-(--lb-link)"
                        aria-pressed={value === message}
                      >
                        {value}
                      </button>
                    ))}
                  </div>
                )}
                {chatIds.length > 0 && (
                  <div className="flex items-center gap-2">
                    <label
                      htmlFor={listId + '-chat'}
                      className="shrink-0 text-sm"
                    >
                      {t('bots.filterChatId')}
                    </label>
                    <Input
                      id={listId + '-chat'}
                      className="h-9 min-w-0"
                      list={listId}
                      value={chatId}
                      placeholder={t('common.optional')}
                      onChange={(e) => {
                        clearResult();
                        setPayloadText('');
                        setChatId(e.target.value);
                      }}
                    />
                    <datalist id={listId}>
                      {chatIds.map((id) => (
                        <option key={id} value={id} />
                      ))}
                    </datalist>
                  </div>
                )}
              </div>
            )}
            {advancedPayloadOpen && (
              <div className="space-y-1.5 rounded-xl bg-muted/70 p-3">
                <label className="text-xs font-medium">
                  {t('bots.dryRunPayload')}
                </label>
                <Textarea
                  value={payloadText}
                  onChange={(e) => {
                    clearResult();
                    setPayloadText(e.target.value);
                  }}
                  className="min-h-[110px] font-mono text-xs"
                  spellCheck={false}
                  placeholder='{"message_text": "hello"}'
                />
                {payloadError ? (
                  <p className="text-xs text-destructive">{payloadError}</p>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    {t('bots.dryRunPayloadHint')}
                  </p>
                )}
              </div>
            )}
          </div>

          {runError && (
            <Alert variant="destructive">
              <AlertCircle className="h-4 w-4" />
              <AlertDescription>{runError}</AlertDescription>
            </Alert>
          )}

          {result && (
            <div role="status" className="rounded-xl bg-muted p-3 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                {result.matched ? (
                  <CheckCircle2 className="size-4 text-emerald-600" />
                ) : (
                  <XCircle className="size-4 text-muted-foreground" />
                )}
                <span>
                  {t(
                    result.matched
                      ? 'bots.dryRunMatched'
                      : position != null
                        ? 'botBindings.stopped'
                        : 'bots.dryRunNotMatched',
                  )}
                </span>
                {position != null && (
                  <span className="text-xs text-muted-foreground">
                    {t('bots.dryRunRuleIndex', { index: position + 1 })}
                  </span>
                )}
              </div>
              {(result.matched || position != null) && target && (
                <p className="mt-1 font-medium wrap-anywhere">
                  {targetName || targetTypeLabel(target.target_type, t)}
                  {targetName && (
                    <span className="ml-2 text-xs font-normal text-muted-foreground">
                      {targetTypeLabel(target.target_type, t)}
                    </span>
                  )}
                </p>
              )}
              {!result.matched && (
                <p className="mt-1 wrap-anywhere">
                  {localizedFailureReason(
                    result.failure_code,
                    result.reason,
                    t,
                  )}
                </p>
              )}
              {group?.enabled === true && (
                <p className="mt-1 text-muted-foreground">
                  {groupReplySummary(group, t).groupSummary}
                </p>
              )}
              {!!(
                result.diagnostic_details?.length ||
                result.diagnostic_steps.length
              ) && (
                <details className="mt-2 text-muted-foreground">
                  <summary className="cursor-pointer text-xs">
                    {t('bots.dryRunDiagnostics')}
                  </summary>
                  <ol className="mt-2 space-y-1 border-t pt-2 text-xs text-muted-foreground">
                    {result.diagnostic_details?.length
                      ? result.diagnostic_details.map((detail, index) => (
                          <li
                            key={`${index}:${String(detail.binding_id ?? '')}`}
                          >
                            {diagnosticDetailLabel(
                              {
                                ...detail,
                                binding_index: rank(
                                  detail.binding_index as number,
                                  detail.binding_id as string,
                                ),
                              },
                              index,
                              t,
                            )}
                          </li>
                        ))
                      : result.diagnostic_steps.map((step, index) => (
                          <li key={`${index}:${step}`}>{step}</li>
                        ))}
                  </ol>
                </details>
              )}
            </div>
          )}
        </div>

        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={() => {
              reset(firstEvent);
              setOpen(false);
            }}
          >
            {t('common.close')}
          </Button>
          <Button type="button" onClick={runDryRun} disabled={isRunning}>
            <Play className="h-4 w-4 mr-1" />
            {isRunning ? t('bots.dryRunRunning') : t('bots.dryRunAction')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
