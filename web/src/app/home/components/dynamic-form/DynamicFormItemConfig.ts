import {
  IDynamicFormItemSchema,
  DynamicFormItemType,
  IDynamicFormItemOption,
  IShowIfCondition,
  SYSTEM_FIELD_PREFIX,
} from '@/app/infra/entities/form/dynamic';
import { I18nObject } from '@/app/infra/entities/common';

export class DynamicFormItemConfig implements IDynamicFormItemSchema {
  id: string;
  name: string;
  default: string | number | boolean | Array<unknown>;
  label: I18nObject;
  required: boolean;
  type: DynamicFormItemType;
  description?: I18nObject;
  options?: IDynamicFormItemOption[];
  allow_custom?: boolean;
  show_if?: IShowIfCondition;
  login_platform?: string;
  url?: string;
  download_filename?: string;
  help_links?: Record<string, string>;
  help_label?: I18nObject;
  bot_field?: string;
  session_types?: string[];
  allow_wildcard?: boolean;

  constructor(params: IDynamicFormItemSchema) {
    this.id = params.id;
    this.name = params.name;
    this.default = params.default;
    this.label = params.label;
    this.required = params.required;
    this.type = params.type;
    this.description = params.description;
    this.options = params.options;
    this.allow_custom = params.allow_custom;
    this.show_if = params.show_if;
    this.login_platform = params.login_platform;
    this.url = params.url;
    this.download_filename = params.download_filename;
    this.help_links = params.help_links;
    this.help_label = params.help_label;
    this.bot_field = params.bot_field;
    this.session_types = params.session_types;
    this.allow_wildcard = params.allow_wildcard;
  }
}

export function isDynamicFormItemType(
  value: string,
): value is DynamicFormItemType {
  return Object.values(DynamicFormItemType).includes(
    value as DynamicFormItemType,
  );
}

export function parseDynamicFormItemType(value: string): DynamicFormItemType {
  const typeMap: Record<string, DynamicFormItemType> = {
    [DynamicFormItemType.SELECT_LLM_MODEL]:
      DynamicFormItemType.LLM_MODEL_SELECTOR,
    [DynamicFormItemType.SELECT_KNOWLEDGE_BASES]:
      DynamicFormItemType.KNOWLEDGE_BASE_MULTI_SELECTOR,
    [DynamicFormItemType.NUMBER]: DynamicFormItemType.FLOAT,
    // Plugin manifests use these aliases. Without them the field falls
    // through to a plain text input and the saved JSON stores strings.
    int: DynamicFormItemType.INT,
    bool: DynamicFormItemType.BOOLEAN,
  };
  if (value in typeMap) {
    return typeMap[value];
  }

  return isDynamicFormItemType(value) ? value : DynamicFormItemType.UNKNOWN;
}

export function getDefaultValues(
  itemConfigList: IDynamicFormItemSchema[],
): Record<string, any> {
  return itemConfigList.reduce(
    (acc, item) => {
      // `__system.*` fields are display-only (resolved from systemContext);
      // their placeholder defaults must not leak into the config values.
      if (item.name.startsWith(SYSTEM_FIELD_PREFIX)) {
        return acc;
      }
      acc[item.name] = item.default;
      if (item.type === DynamicFormItemType.RICH_TOOLS_SELECTOR) {
        acc['enable-all-tools'] = true;
      }
      if (item.type === DynamicFormItemType.RESOURCES_SELECTOR) {
        acc['mcp-resources'] = [];
        acc['mcp-resource-agent-read-enabled'] = true;
      }
      return acc;
    },

    {} as Record<string, any>,
  );
}
