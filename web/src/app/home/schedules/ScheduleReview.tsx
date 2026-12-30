import { useTranslation } from 'react-i18next';
import type { Agent, Bot } from '@/app/infra/entities/api';
import {
  cadencePayload,
  scheduleDescription,
  type ScheduleDraft,
} from './helpers';

export default function ScheduleReview({
  draft,
  agents,
  bots,
}: {
  draft: ScheduleDraft;
  agents: Agent[];
  bots: Bot[];
}) {
  const { t } = useTranslation();
  const kind = draft.action_type;
  const fields = [
    [t('schedules.action'), t(`schedules.kinds.${kind}.title`)],
    [
      t('schedules.sections.when'),
      scheduleDescription(cadencePayload(draft), t, draft.timezone),
    ],
    [t('schedules.timezone'), draft.timezone],
  ];
  if (kind !== 'agent') {
    fields.push(
      [
        t('schedules.bot'),
        bots.find((bot) => bot.uuid === draft.bot_uuid)?.name || draft.bot_uuid,
      ],
      [t('schedules.sendTo'), `${draft.target_type}_${draft.target_id.trim()}`],
    );
  }
  if (
    kind === 'agent' ||
    (kind === 'conversation' && draft.processor_mode === 'agent')
  ) {
    fields.push([
      t('schedules.agent'),
      agents.find((agent) => agent.uuid === draft.agent_uuid)?.name ||
        draft.agent_uuid,
    ]);
  }
  if (kind === 'agent' && draft.sandbox_group.trim()) {
    fields.push([t('schedules.sandboxGroup'), draft.sandbox_group.trim()]);
  }
  if (kind === 'conversation') {
    if (draft.processor_mode === 'route')
      fields.push([t('schedules.handledBy'), t('schedules.handledByRoute')]);
    fields.push([
      t('schedules.allowSkip'),
      t(draft.allow_skip ? 'schedules.yes' : 'schedules.no'),
    ]);
  }
  fields.push([
    t(kind === 'bot_message' ? 'schedules.message' : 'schedules.prompt'),
    kind === 'bot_message' ? draft.message : draft.prompt_template,
  ]);
  if (draft.description.trim())
    fields.push([t('schedules.note'), draft.description.trim()]);
  return (
    <div className="space-y-4 rounded-2xl border bg-card p-5 text-sm wrap-anywhere">
      <dl className="grid gap-3">
        {fields.map(([label, value]) => (
          <div
            key={label}
            className="grid grid-cols-[32%_minmax(0,1fr)] gap-3 @md/flow:gap-4"
          >
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="whitespace-pre-wrap font-medium">{value}</dd>
          </div>
        ))}
      </dl>
      <dl className="grid gap-3 border-t pt-4 text-xs @md/flow:grid-cols-3">
        {[
          [
            t('schedules.timeoutMinutes'),
            Math.max(1, Number(draft.timeout_minutes) || 5),
          ],
          [
            t('schedules.retries'),
            t(`schedules.retryOptions.${draft.max_attempts}`),
          ],
          [
            t('schedules.catchUp'),
            t(draft.catch_up ? 'schedules.catchUpOn' : 'schedules.catchUpOff'),
          ],
        ].map(([label, value]) => (
          <div
            key={label}
            className="flex justify-between gap-2 @md/flow:flex-col"
          >
            <dt className="text-muted-foreground">{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}
