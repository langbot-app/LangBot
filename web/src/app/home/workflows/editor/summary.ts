import { useCallback } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import {
  AlarmClock,
  MessageCircle,
  Radio,
  SquareTerminal,
  Webhook,
  type LucideIcon,
} from 'lucide-react';
import type { WorkflowStep, WorkflowTrigger } from '@/app/infra/entities/api';
import {
  eventGroupLabel,
  eventPatternLabel,
} from '@/app/home/components/event-patterns/event-pattern-groups';
import { triggerOf } from '../lib/flow';
import { readField } from '../lib/ports';
import { isUnary } from '../lib/types';
import { scheduleSummary } from '../lib/schedule';
import { parseTemplate } from '../lib/template';
import { paramLabel } from './params';
import type { EditorResources } from './EditorContext';
import { extractI18nObject } from '@/i18n/I18nProvider';

type Label = (path: string) => { text: string };

export const TRIGGER_ICONS: Record<WorkflowTrigger['type'], LucideIcon> = {
  message: MessageCircle,
  command: SquareTerminal,
  schedule: AlarmClock,
  event: Radio,
  webhook: Webhook,
};

export const startIcon = (step: WorkflowStep): LucideIcon =>
  TRIGGER_ICONS[triggerOf(step).type] ?? MessageCircle;

/** What a start listens to, e.g. "Member joined" or "/weather". */
export function triggerTitle(trigger: WorkflowTrigger, t: TFunction): string {
  switch (trigger.type) {
    case 'event': {
      const events = (trigger.events as string[]) ?? [];
      return (
        events
          .map((event) =>
            event.endsWith('.*')
              ? t('workflows.starts.wholeGroup', {
                  name: eventGroupLabel(event.slice(0, -2), t),
                })
              : eventPatternLabel(event, t),
          )
          .join('、') || t('workflows.triggers.kinds.event')
      );
    }
    case 'command':
      return `/${trigger.name || '…'}`;
    case 'schedule':
      return scheduleSummary(trigger, t);
    default:
      return t(`workflows.triggers.kinds.${trigger.type ?? 'message'}`);
  }
}

export function useStepTitle() {
  const { t } = useTranslation();
  return useCallback(
    (step: WorkflowStep) =>
      step.name ||
      (step.type === 'start'
        ? triggerTitle(triggerOf(step), t)
        : t(`workflows.steps.${step.type}`)),
    [t],
  );
}

/** Name of a template field, given its config path. */
export function useFieldLabel() {
  const { t, i18n } = useTranslation();
  return useCallback(
    (step: WorkflowStep, path: string) => {
      const [head, index, , rule] = path.split('.');
      if (head === 'agent') return t('workflows.llm.prompt');
      // A whole list, as shown for a run, or a name of the step's own.
      if (
        index === undefined &&
        ['cases', 'categories', 'fields', 'items', 'rows', 'input'].includes(
          head,
        ) &&
        i18n.exists(`workflows.${step.type}.${head}`)
      )
        return t(`workflows.${step.type}.${head}`);
      if (head === 'cases' && index !== undefined) {
        const cases =
          (step.config.cases as { label?: string; rules?: unknown[] }[]) ?? [];
        const name =
          cases[Number(index)]?.label ||
          t('workflows.branches.unnamed', { index: Number(index) + 1 });
        return (cases[Number(index)]?.rules?.length ?? 0) > 1
          ? `${name}-${Number(rule) + 1}`
          : name;
      }
      if (head === 'items' && index !== undefined) {
        const items = (step.config.items as { key?: string }[]) ?? [];
        return items[Number(index)]?.key || t('workflows.ports.value');
      }
      const last = path.split('.').pop()!;
      if (step.type === 'operation') return paramLabel(last, t);
      if (
        step.type === 'transform' &&
        ['from', 'to', 'fallback', 'find', 'with', 'by'].includes(last)
      )
        return t(`workflows.transform.${last}`);
      for (const key of [
        `workflows.ports.${head}`,
        `workflows.platform.params.${last}`,
      ])
        if (i18n.exists(key)) return t(key);
      return last;
    },
    [t, i18n],
  );
}

export function plainTemplate(value: unknown, label: Label) {
  if (typeof value !== 'string') return '';
  return parseTemplate(value)
    .map((segment) =>
      segment.kind === 'text'
        ? segment.text
        : `「${label(segment.path).text}」`,
    )
    .join('')
    .replace(/\s+/g, ' ')
    .trim();
}

/** A comparison in words, e.g. "Group chat is yes". */
export function conditionText(
  step: WorkflowStep,
  field: string,
  t: TFunction,
  label: Label,
) {
  const rule = readField(step.config, field.replace(/\.left$/, '')) as
    { left?: unknown; op?: string; right?: unknown } | undefined;
  const left = plainTemplate(rule?.left, label);
  if (!left || !rule?.op) return left;
  const op = t(`workflows.condition.op.${rule.op}`);
  return isUnary(rule.op)
    ? `${left} ${op}`
    : `${left} ${op} ${plainTemplate(rule.right, label) || '…'}`;
}

/** One-line description shown under a step's name on the canvas. */
export function stepSummary(
  step: WorkflowStep,
  t: TFunction,
  resources: EditorResources,
  label: Label,
): string {
  const config = step.config;
  const model = () =>
    resources.models.find((item) => item.uuid === config.model_uuid)?.name ??
    t('workflows.summary.noModel');
  const count = (key: string) =>
    Array.isArray(config[key]) ? (config[key] as unknown[]).length : 0;
  switch (step.type) {
    case 'start':
      return triggerOf(step).type === 'message'
        ? t('workflows.steps.start')
        : `${t('workflows.steps.start')} · ${t(`workflows.triggers.kinds.${triggerOf(step).type}`)}`;
    case 'llm':
      return model();
    case 'classify':
      return t('workflows.summary.classify', {
        count: count('categories'),
        model: model(),
      });
    case 'extract':
      return (
        ((config.fields as { key?: string }[]) ?? [])
          .map((field) => field.key)
          .filter(Boolean)
          .join('、') || model()
      );
    case 'condition':
      return t('workflows.summary.condition', { count: count('cases') });
    case 'remember':
      return `${t(`workflows.remember.scope.${String(config.scope ?? 'run')}`)} · ${(
        (config.items as { key?: string }[]) ?? []
      )
        .map((item) => item.key)
        .filter(Boolean)
        .join('、')}`;
    case 'agent': {
      const runner = (config.agent as { runner?: { id?: string } } | undefined)
        ?.runner?.id;
      const option = resources.runners?.stages
        .find((stage) => stage.name === 'runner')
        ?.config.find((item) => item.name === 'id')
        ?.options?.find((item) => item.name === runner);
      return option
        ? extractI18nObject(option.label)
        : t('workflows.agent.noRunner');
    }
    case 'agent_receipt':
      return [
        config.dispatch_id,
        t(`workflows.delegation.${String(config.action || 'wait')}`),
      ]
        .filter(Boolean)
        .join(' · ');
    case 'dispatch_agent':
    case 'call': {
      const target =
        config.target_type === 'workflow'
          ? resources.workflows.find((item) => item.uuid === config.target_uuid)
          : resources.processors.find(
              (item) => item.uuid === config.target_uuid,
            );
      return target
        ? `${target.emoji ?? ''} ${target.name}`.trim()
        : t('workflows.summary.noTarget');
    }
    case 'tool':
      return String(config.tool || '') || t('workflows.tool.choose');
    case 'ask':
      return plainTemplate(config.text, label) || t('workflows.summary.empty');
    case 'operation': {
      const operation = resources.operations.find(
        (item) => item.id === config.operation,
      );
      return operation
        ? extractI18nObject(operation.label)
        : String(config.operation || '') || t('workflows.operation.choose');
    }
    case 'set':
      return (
        (config.items as { key?: string; type?: string; value?: string }[]) ??
        []
      )
        .filter((item) => item.key)
        .map(
          (item) =>
            `${item.key} = ${
              item.type === 'boolean'
                ? t(
                    item.value === 'false'
                      ? 'workflows.types.no'
                      : 'workflows.types.yes',
                  )
                : plainTemplate(item.value, label) || '…'
            }`,
        )
        .join('、');
    case 'transform':
      return t(`workflows.transform.modes.${String(config.mode ?? 'map')}`);
    case 'reply':
      return plainTemplate(config.text, label) || t('workflows.summary.empty');
    case 'send':
      return `${t(`workflows.send.${config.target_type === 'person' ? 'person' : 'group'}`)} ${plainTemplate(config.target_id, label)}`;
    case 'http':
      return `${String(config.method ?? 'GET')} ${plainTemplate(config.url, label) || '—'}`;
    case 'handoff': {
      const target =
        config.target_type === 'workflow'
          ? resources.workflows.find((item) => item.uuid === config.target_uuid)
              ?.name
          : resources.processors.find(
              (item) => item.uuid === config.target_uuid,
            )?.name;
      return target ?? t('workflows.summary.noTarget');
    }
    case 'platform': {
      const action = String(config.action ?? '');
      const tool = resources.platformTools.find((item) => item.name === action);
      if (tool) return extractI18nObject(tool.label);
      if (action === 'call_platform_api') {
        const name = (config.params as { action?: string } | undefined)?.action;
        return name || t('workflows.platform.actions.custom');
      }
      return action
        ? t(`workflows.platform.actions.${action}`)
        : t('workflows.stepDesc.platform');
    }
    case 'loop':
      return plainTemplate(config.items, label) || t('workflows.stepDesc.loop');
    case 'delay':
      return t('workflows.delay.summary', {
        amount: typeof config.amount === 'number' ? config.amount : '…',
        unit: t(`workflows.delay.units.${String(config.unit ?? 'minutes')}`),
      });
    case 'table':
      return t(`workflows.table.actions.${String(config.action ?? 'find')}`);
    default:
      return t(`workflows.stepDesc.${step.type}`);
  }
}
