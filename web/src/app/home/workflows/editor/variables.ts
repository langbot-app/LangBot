import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import type { WorkflowStep } from '@/app/infra/entities/api';
import { rememberedKeys } from '../lib/catalog';
import { startsOf, upstreamStarts, upstreamSteps } from '../lib/flow';
import { commonStartKeys, outputKeys, outputPath } from '../lib/ports';
import { useEditor } from './EditorContext';
import { useStepTitle } from './summary';

export interface VariableOption {
  path: string;
  label: string;
  sample?: unknown;
}

export interface VariableGroup {
  key: string;
  title: string;
  step?: WorkflowStep;
  options: VariableOption[];
}

export function useOutputLabel() {
  const { t, i18n } = useTranslation();
  return useCallback(
    (key: string) => {
      const label = (name: string) =>
        i18n.exists(`workflows.outputs.${name}`)
          ? t(`workflows.outputs.${name}`)
          : name;
      if (key.startsWith('event.')) {
        const field = key.slice(6);
        const fieldKey = `workflows.eventFields.${field.replace(/\./g, '_')}`;
        return `${label('event')} · ${i18n.exists(fieldKey) ? t(fieldKey) : field}`;
      }
      if (key.startsWith('memory.')) {
        const [, scope, ...name] = key.split('.');
        return `${t(`workflows.remember.scope.${scope}`)} · ${name.join('.')}`;
      }
      if (key.startsWith('args.')) return `${label('args')} · ${key.slice(5)}`;
      return label(key);
    },
    [t, i18n],
  );
}

/** Value an output had in the latest test run. */
export function sampleOf(
  outputs: Record<string, unknown> | undefined,
  step: WorkflowStep,
  key: string,
): unknown {
  const path =
    step.type === 'remember'
      ? `value.${key.split('.').slice(2).join('.')}`
      : key;
  return path
    .split('.')
    .reduce<unknown>(
      (value, part) =>
        value && typeof value === 'object'
          ? (value as Record<string, unknown>)[part]
          : undefined,
      outputs,
    );
}

/** Variables a step may reference: outputs of every step before it, plus memory. */
export function useVariableGroups(stepId: string): VariableGroup[] {
  const { t } = useTranslation();
  const { graph, lastRun } = useEditor();
  const outputLabel = useOutputLabel();
  const title = useStepTitle();
  const upstream = upstreamSteps(graph, stepId);
  const starts = upstream.filter((step) => step.type === 'start');
  const groups: VariableGroup[] = upstream
    .filter((step) => step.type !== 'remember')
    .map((step) => ({
      key: step.id,
      title: title(step),
      step,
      options: outputKeys(step).map((key) => ({
        path: outputPath(step, key),
        label: outputLabel(key),
        sample: sampleOf(lastRun[step.id]?.outputs, step, key),
      })),
    }))
    .filter((group) => group.options.length > 0);
  if (starts.length > 1) {
    // Shared by several flows: read whichever start fired.
    const fired = starts.find((step) => lastRun[step.id]);
    groups.unshift({
      key: 'trigger',
      title: t('workflows.starts.current'),
      options: commonStartKeys(starts).map((key) => ({
        path: `trigger.${key}`,
        label: outputLabel(key),
        sample: fired && sampleOf(lastRun[fired.id]?.outputs, fired, key),
      })),
    });
  }
  const memory = upstream.flatMap(rememberedKeys);
  if (memory.length) {
    groups.push({
      key: 'memory',
      title: t('workflows.variables.memory'),
      options: [...new Set(memory)].map((path) => ({
        path: `memory.${path}`,
        label: `${t(`workflows.remember.scope.${path.split('.')[0]}`)} · ${path.split('.').slice(1).join('.')}`,
      })),
    });
  }
  return groups;
}

/** Human label of a reference path, e.g. "收到消息 · 文本". */
export function useRefLabel(stepId?: string) {
  const { t } = useTranslation();
  const { graph } = useEditor();
  const outputLabel = useOutputLabel();
  const title = useStepTitle();
  return useCallback(
    (path: string): { text: string; known: boolean } => {
      const [head, ...rest] = path.split('.');
      const key = rest.join('.');
      if (head === 'memory') {
        const [scope, ...name] = rest;
        return {
          text: `${t(`workflows.remember.scope.${scope}`)} · ${name.join('.')}`,
          known: true,
        };
      }
      const starts = stepId ? upstreamStarts(graph, stepId) : startsOf(graph);
      const step =
        head === 'trigger'
          ? starts.length === 1
            ? starts[0]
            : undefined
          : graph.nodes.find((node) => node.id === head);
      if (!step && head !== 'trigger') return { text: path, known: false };
      return {
        text: [
          step ? title(step) : t('workflows.starts.current'),
          ...(rest[0] === 'event' || rest[0] === 'args'
            ? [outputLabel(key)]
            : [outputLabel(rest[0] ?? ''), ...rest.slice(1)]),
        ].join(' · '),
        known: key !== '',
      };
    },
    [graph, stepId, t, outputLabel, title],
  );
}

export function formatSample(value: unknown): string {
  if (value === undefined || value === null || value === '') return '';
  const text = typeof value === 'string' ? value : JSON.stringify(value);
  return text.length > 40 ? `${text.slice(0, 40)}…` : text;
}
