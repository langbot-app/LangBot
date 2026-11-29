import type { TFunction } from 'i18next';
import i18n from 'i18next';
import type { EditorResources } from './EditorContext';

/** What a parameter of an operation or tool is called; unknown ones keep their own name. */
export function paramLabel(key: string, t: TFunction): string {
  const path = `workflows.params.${key}`;
  return i18n.exists(path) ? t(path) : key;
}

/** Translation key of one fixed choice, when it has a name. */
export function paramChoice(key: string, value: string): string | undefined {
  const path = `workflows.paramChoices.${key}.${value}`;
  return i18n.exists(path) ? path : undefined;
}

/** A fixed parameter value as people know it, e.g. a bot's name instead of its id. */
export function paramText(
  path: string,
  value: unknown,
  resources: EditorResources,
  t: TFunction,
): string | undefined {
  if (typeof value !== 'string' || !path.startsWith('params.'))
    return undefined;
  const key = path.slice('params.'.length);
  const choice = paramChoice(key, value);
  return choice
    ? t(choice)
    : paramEntities(key, resources).find((item) => item.value === value)?.label;
}

/** Things of this workspace a parameter points to, by the name of the parameter. */
export function paramEntities(
  key: string,
  resources: EditorResources,
): { value: string; label: string }[] {
  const named = (items: { uuid?: string; name: string }[]) =>
    items
      .filter((item) => item.uuid)
      .map((item) => ({ value: item.uuid!, label: item.name }));
  const processors = (kind: string) =>
    named(resources.processors.filter((item) => item.kind === kind));
  switch (key) {
    case 'bot_uuid':
      return named(resources.bots);
    case 'pipeline_uuid':
      return processors('pipeline');
    case 'agent_uuid':
      return processors('agent');
    case 'workflow_uuid':
      return named(resources.workflows);
    case 'kb_id':
    case 'kb_uuid':
    case 'knowledge_base_uuid':
      return named(resources.knowledgeBases);
    case 'llm_model_uuid':
      return named(resources.models);
    default:
      return [];
  }
}
