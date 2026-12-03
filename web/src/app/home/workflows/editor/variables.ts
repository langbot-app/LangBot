import { useCallback } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import type { WorkflowStep } from '@/app/infra/entities/api';
import { rememberedKeys, writesMemory } from '../lib/catalog';
import { startsOf, upstreamStarts, upstreamSteps } from '../lib/flow';
import { commonStartKeys, outputKeys, outputPath } from '../lib/ports';
import { outputInfo, pathInfo, type ValueInfo } from '../lib/types';
import { useEditor } from './EditorContext';
import { useStepTitle } from './summary';

export interface VariableOption {
  path: string;
  label: string;
  sample?: unknown;
  info: ValueInfo;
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
        return i18n.exists(fieldKey) ? t(fieldKey) : field;
      }
      if (key.startsWith('memory.')) {
        const [, scope, ...name] = key.split('.');
        // Values of this run are simply known by their name.
        if (scope === 'run') return name.join('.');
        return `${t(`workflows.remember.scope.${scope}`)} · ${name.join('.')}`;
      }
      if (key.startsWith('args.')) return key.slice(5);
      if (key.startsWith('row.')) return `${label('row')} · ${key.slice(4)}`;
      if (key.startsWith('result.')) {
        const fieldKey = `workflows.resultFields.${key.slice(7).replace(/\./g, '_')}`;
        return i18n.exists(fieldKey) ? t(fieldKey) : key.slice(7);
      }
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
      : step.type === 'set'
        ? key.split('.').slice(2).join('.')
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
    .filter((step) => !writesMemory(step))
    .map((step) => ({
      key: step.id,
      title: title(step),
      step,
      options: outputKeys(step).map((key) => ({
        path: outputPath(step, key),
        label: outputLabel(key),
        sample: sampleOf(lastRun[step.id]?.outputs, step, key),
        info: outputInfo(graph, step, key),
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
        info: pathInfo(graph, stepId, `trigger.${key}`),
      })),
    });
  }
  // Named values: one entry per name, however many steps set it.
  const writers = upstream.filter(writesMemory);
  const memory = (scoped: (path: string) => boolean): VariableOption[] =>
    [...new Set(writers.flatMap(rememberedKeys))].filter(scoped).map((path) => {
      const ran = writers.filter(
        (step) => lastRun[step.id] && rememberedKeys(step).includes(path),
      );
      const last = ran.sort((a, b) => lastRun[b.id].seq - lastRun[a.id].seq)[0];
      const key = `memory.${path}`;
      return {
        path: key,
        label: outputLabel(key),
        sample: last && sampleOf(lastRun[last.id].outputs, last, key),
        info: pathInfo(graph, stepId, key),
      };
    });
  for (const [key, title, options] of [
    [
      'run',
      t('workflows.variables.run'),
      memory((path) => path.startsWith('run.')),
    ],
    [
      'memory',
      t('workflows.variables.memory'),
      memory((path) => !path.startsWith('run.')),
    ],
  ] as const)
    if (options.length)
      // Set on purpose for later steps, so these come first.
      groups[key === 'run' ? 'unshift' : 'push']({ key, title, options });
  const settings = graph.settings ?? [];
  if (settings.length)
    groups.push({
      key: 'settings',
      title: t('workflows.settings.title'),
      options: settings.map((item) => ({
        path: `settings.${item.key}`,
        label: item.label || item.key,
        sample: item.type === 'secret' ? undefined : item.value,
        info: pathInfo(graph, stepId, `settings.${item.key}`),
      })),
    });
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
      if (head === 'settings') {
        const item = graph.settings?.find((setting) => setting.key === key);
        return {
          text: item?.label || item?.key || path,
          known: Boolean(item),
        };
      }
      if (head === 'memory') {
        return { text: outputLabel(path), known: rest.length > 1 };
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

/** Branch results name the branch, also the one nobody named. */
export function branchValue(
  step: WorkflowStep | undefined,
  key: string,
  value: unknown,
  t: TFunction,
): unknown {
  return value === 'else' &&
    ((step?.type === 'condition' && key === 'matched') ||
      (step?.type === 'classify' && key === 'category'))
    ? t('workflows.branches.else')
    : value;
}

/** A value in a few plain words. */
export function formatSample(value: unknown, t: TFunction): string {
  if (value === undefined || value === null || value === '') return '';
  if (typeof value === 'boolean')
    return t(value ? 'workflows.types.yes' : 'workflows.types.no');
  let text = String(value);
  if (Array.isArray(value))
    text =
      value.length && value.every((item) => typeof item !== 'object')
        ? value.map((item) => formatSample(item, t)).join('、')
        : t('workflows.types.items', { count: value.length });
  else if (typeof value === 'object')
    text = t('workflows.types.fields', { count: Object.keys(value).length });
  return text.length > 40 ? `${text.slice(0, 40)}…` : text;
}
