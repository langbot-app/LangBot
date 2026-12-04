import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { History, Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { Input } from '@/components/ui/input';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';
import { cn } from '@/lib/utils';
import { backendClient } from '@/app/infra/http';
import type { Agent, Bot } from '@/app/infra/entities/api';
import {
  BotOption,
  ProcessorOption,
} from '@/app/home/components/entity-select/EntityOptions';
import { formatDateTime, sessionTarget, type ScheduleDraft } from './helpers';
import { ACTION_ICONS, Choice, Field } from './parts';
import ProactiveNotice from '@/app/home/components/proactive/ProactiveNotice';

const KINDS = ['conversation', 'bot_message', 'agent'] as const;

type Set = <K extends keyof ScheduleDraft>(
  key: K,
  value: ScheduleDraft[K],
) => void;

/** Chats this bot talked in recently, to pick a target without typing IDs. */
function RecentChats({
  botUuid,
  onPick,
}: {
  botUuid: string;
  onPick: (target: { target_type: string; target_id: string }) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [sessions, setSessions] = useState<
    Array<{ type: string; id: string; label: string; last: string }>
  >([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!open || !botUuid) return;
    let cancelled = false;
    setLoading(true);
    backendClient
      .getBotSessions(botUuid, { limit: 50, offset: 0 })
      .then(({ sessions: rows }) => {
        if (cancelled) return;
        const seen = new Set<string>();
        const items = [];
        for (const row of rows) {
          const target = sessionTarget(row.session_id);
          if (!target) continue;
          const key = `${target.target_type}_${target.target_id}`;
          if (seen.has(key)) continue;
          seen.add(key);
          items.push({
            type: target.target_type,
            id: target.target_id,
            label:
              target.target_type === 'person' && row.user_name
                ? row.user_name
                : target.target_id,
            last: row.last_activity,
          });
        }
        setSessions(items);
      })
      .catch(() => setSessions([]))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [botUuid, open]);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          className="shrink-0"
          disabled={!botUuid}
          title={t('schedules.recentChats')}
        >
          <History className="size-4" />
          <span className="hidden sm:inline">{t('schedules.recentChats')}</span>
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-80 p-0" align="end">
        <Command>
          <CommandList className="max-h-72">
            {loading ? (
              <div className="flex justify-center p-4">
                <Loader2 className="size-4 animate-spin text-muted-foreground" />
              </div>
            ) : (
              <>
                <CommandEmpty>{t('schedules.noRecentChats')}</CommandEmpty>
                <CommandGroup>
                  {sessions.map((item) => (
                    <CommandItem
                      key={`${item.type}_${item.id}`}
                      value={`${item.type}_${item.id} ${item.label}`}
                      onSelect={() => {
                        onPick({ target_type: item.type, target_id: item.id });
                        setOpen(false);
                      }}
                    >
                      <span className="flex min-w-0 flex-1 flex-col">
                        <span className="truncate">
                          {item.type === 'group'
                            ? t('schedules.targetGroup')
                            : t('schedules.targetPerson')}{' '}
                          · {item.label}
                        </span>
                        <span className="truncate text-xs text-muted-foreground">
                          {item.label !== item.id && `${item.id} · `}
                          {formatDateTime(item.last)}
                        </span>
                      </span>
                    </CommandItem>
                  ))}
                </CommandGroup>
              </>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

/** "What to do" for schedules created on this page. */
export default function ActionFields({
  draft,
  set,
  agents,
  bots,
}: {
  draft: ScheduleDraft;
  set: Set;
  agents: Agent[];
  bots: Bot[];
}) {
  const { t } = useTranslation();
  const inChat = draft.action_type !== 'agent';
  const agentOptions = agents
    .filter(
      (agent) => agent.kind === 'agent' || agent.kind === 'event_processor',
    )
    .map((agent) => ({
      value: agent.uuid || '',
      label: (
        <ProcessorOption
          kind={agent.kind}
          emoji={agent.emoji}
          name={agent.name}
        />
      ),
    }));
  const agentPicker = (
    <Field label={t('schedules.agent')}>
      <Choice
        label={t('schedules.agent')}
        value={draft.agent_uuid}
        onChange={(value) => set('agent_uuid', value)}
        placeholder={t('schedules.selectAgent')}
        options={agentOptions}
      />
    </Field>
  );

  return (
    <>
      <div
        role="radiogroup"
        aria-label={t('schedules.action')}
        className="grid gap-2 sm:grid-cols-3"
      >
        {KINDS.map((type) => {
          const Icon = ACTION_ICONS[type];
          const active = draft.action_type === type;
          return (
            <button
              key={type}
              type="button"
              role="radio"
              aria-checked={active}
              onClick={() => set('action_type', type)}
              className={cn(
                'flex items-start gap-3 rounded-lg border p-3 text-left transition-colors',
                active
                  ? 'border-blue-500 bg-blue-500/5 ring-1 ring-blue-500'
                  : 'hover:bg-muted/50',
              )}
            >
              <Icon
                className={cn(
                  'mt-0.5 size-4 shrink-0',
                  active
                    ? 'text-blue-600 dark:text-blue-400'
                    : 'text-muted-foreground',
                )}
              />
              <span>
                <span className="block text-sm font-medium">
                  {t(`schedules.kinds.${type}.title`)}
                </span>
                <span className="block text-xs text-muted-foreground">
                  {t(`schedules.kinds.${type}.hint`)}
                </span>
              </span>
            </button>
          );
        })}
      </div>

      {inChat && (
        <div className="grid gap-4 rounded-lg border bg-muted/20 p-4">
          <Field label={t('schedules.bot')}>
            {bots.length ? (
              <Choice
                label={t('schedules.bot')}
                value={draft.bot_uuid}
                onChange={(value) => set('bot_uuid', value)}
                placeholder={t('schedules.selectBot')}
                options={bots.map((bot) => ({
                  value: bot.uuid || '',
                  label: <BotOption bot={bot} />,
                }))}
              />
            ) : (
              <p className="text-sm text-muted-foreground">
                {t('schedules.noBots')}
              </p>
            )}
          </Field>
          <ProactiveNotice
            adapter={bots.find((bot) => bot.uuid === draft.bot_uuid)?.adapter}
            className="-mt-2"
          />
          <Field
            label={
              draft.action_type === 'conversation'
                ? t('schedules.inChat')
                : t('schedules.sendTo')
            }
            hint={t('schedules.targetHint')}
          >
            <div className="flex gap-2">
              <Choice
                className="w-24 shrink-0"
                label={t('schedules.targetType')}
                value={draft.target_type}
                onChange={(value) => set('target_type', value)}
                options={[
                  { value: 'group', label: t('schedules.targetGroup') },
                  { value: 'person', label: t('schedules.targetPerson') },
                ]}
              />
              <Input
                aria-label={t('schedules.targetId')}
                value={draft.target_id}
                placeholder={t('schedules.targetIdPlaceholder')}
                onChange={(event) => set('target_id', event.target.value)}
              />
              <RecentChats
                botUuid={draft.bot_uuid}
                onPick={(target) => {
                  set('target_type', target.target_type);
                  set('target_id', target.target_id);
                }}
              />
            </div>
          </Field>
        </div>
      )}

      {draft.action_type === 'conversation' && (
        <>
          <Field
            label={t('schedules.handledBy')}
            hint={
              draft.processor_mode === 'route'
                ? t('schedules.handledByRouteHint')
                : undefined
            }
          >
            <Choice
              label={t('schedules.handledBy')}
              value={draft.processor_mode}
              onChange={(value) =>
                set('processor_mode', value as ScheduleDraft['processor_mode'])
              }
              options={[
                { value: 'route', label: t('schedules.handledByRoute') },
                { value: 'agent', label: t('schedules.handledByAgent') },
              ]}
            />
          </Field>
          {draft.processor_mode === 'agent' && agentPicker}
        </>
      )}
      {draft.action_type === 'agent' && agentPicker}

      {draft.action_type === 'bot_message' ? (
        <Field label={t('schedules.message')} htmlFor="schedule-message">
          <Textarea
            id="schedule-message"
            rows={4}
            value={draft.message}
            placeholder={t('schedules.messagePlaceholder')}
            onChange={(event) => set('message', event.target.value)}
          />
        </Field>
      ) : (
        <Field
          label={t('schedules.prompt')}
          htmlFor="schedule-prompt"
          hint={
            draft.action_type === 'conversation'
              ? t('schedules.instructionHint')
              : t('schedules.backgroundHint')
          }
        >
          <Textarea
            id="schedule-prompt"
            rows={4}
            value={draft.prompt_template}
            placeholder={
              draft.action_type === 'conversation'
                ? t('schedules.instructionPlaceholder')
                : t('schedules.promptPlaceholder')
            }
            onChange={(event) => set('prompt_template', event.target.value)}
          />
        </Field>
      )}

      {draft.action_type === 'conversation' && (
        <label className="flex items-center justify-between gap-4 rounded-lg border p-3">
          <span>
            <span className="block text-sm font-medium">
              {t('schedules.allowSkip')}
            </span>
            <span className="block text-xs text-muted-foreground">
              {t('schedules.allowSkipHint')}
            </span>
          </span>
          <Switch
            checked={draft.allow_skip}
            onCheckedChange={(value) => set('allow_skip', value)}
            aria-label={t('schedules.allowSkip')}
          />
        </label>
      )}
    </>
  );
}
