import { useTranslation } from 'react-i18next';
import type { IDynamicFormItemOption } from '@/app/infra/entities/form/dynamic';
import { extractI18nObject } from '@/i18n/I18nProvider';
import {
  isDeprecatedCodingRunner,
  isRuntimeRunnerId,
} from '@/app/home/pipelines/pipeline-config-safety';

/** Append a machine ID only when two connected programs have the same label. */
export function distinguishMachines<T extends IDynamicFormItemOption>(
  options: T[],
) {
  const machines = new Map<string, string[]>();
  const nodeOf = (id: string) => id.slice('runtime:'.length).split('/')[0];
  for (const option of options) {
    if (!isRuntimeRunnerId(option.name)) continue;
    const label = extractI18nObject(option.label);
    const nodes = machines.get(label) ?? [];
    nodes.push(nodeOf(option.name));
    machines.set(label, nodes);
  }
  return options.map((option) => {
    if (!isRuntimeRunnerId(option.name)) return option;
    const name = extractI18nObject(option.label);
    const peers = machines.get(name);
    if (!peers || peers.length < 2) return option;
    const node = nodeOf(option.name);
    const suffix = node.slice(-8);
    const collision = peers.some(
      (peer) => peer !== node && peer.endsWith(suffix),
    );
    const label = `${name} #${collision ? node : suffix}`;
    return { ...option, label: { en_US: label, zh_Hans: label } };
  });
}

export function CodingPluginNotice({ id }: { id: string }) {
  const { t } = useTranslation();
  if (!isDeprecatedCodingRunner(id)) return null;
  return (
    <p role="note" className="text-xs text-amber-700 dark:text-amber-400">
      {t('agents.deprecatedCodingRunner')}
    </p>
  );
}
