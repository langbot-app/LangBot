import { useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Wrench } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { getDefaultValues } from '@/app/home/components/dynamic-form/DynamicFormItemConfig';
import {
  SubsetForm,
  groupRunnerFields,
} from '@/app/home/components/runner-layout/RunnerConfigLayout';
import AgentApiToolPicker from '@/app/home/agents/components/AgentApiToolPicker';
import RunnerSelect from '@/app/home/agents/components/RunnerSelect';
import type { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';
import type { PipelineConfigTab } from '@/app/infra/entities/pipeline';
import type { PluginTool } from '@/app/infra/entities/api';
import { extractI18nObject } from '@/i18n/I18nProvider';
import { useEditor } from './EditorContext';
import FieldsEditor from './FieldsEditor';
import { Field, OptionSelect, ProcessorSelect, useFieldError } from './fields';
import { Advanced, rowsOf, str, type FormProps } from './forms';
import ParamFields, { type ParamSchema } from './ParamFields';
import TemplateField from './TemplateField';
import ToolSelect from './ToolSelect';

type Values = Record<string, unknown>;

const record = (value: unknown): Values =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Values)
    : {};
const names = (value: unknown) =>
  Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string')
    : [];

const RUNNER_SCOPES = [
  'plugin',
  'mcp',
  'skill',
  'builtin',
  'platform',
] as const;

/** Whether the answer goes out by itself or only to later steps. */
function Deliver({
  value,
  onChange,
  canDispatch = false,
}: {
  value: string;
  onChange: (value: string) => void;
  canDispatch?: boolean;
}) {
  const { t } = useTranslation();
  const modes = canDispatch
    ? ['collect', 'reply', 'dispatch']
    : ['collect', 'reply'];
  return (
    <Field
      label={t('workflows.agent.deliver')}
      hint={t(`workflows.agent.deliverHint.${value}`)}
    >
      <OptionSelect
        value={value}
        ariaLabel={t('workflows.agent.deliver')}
        onChange={onChange}
        options={modes.map((item) => ({
          value: item,
          label: t(`workflows.agent.deliverTo.${item}`),
        }))}
      />
    </Field>
  );
}

function SwitchRow({
  title,
  hint,
  checked,
  onChange,
}: {
  title: string;
  hint: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <div className="flex items-center justify-between gap-4 rounded-lg border px-3 py-2.5">
      <div>
        <p className="text-sm font-medium">{title}</p>
        <p className="text-xs text-muted-foreground">{hint}</p>
      </div>
      <Switch checked={checked} onCheckedChange={onChange} aria-label={title} />
    </div>
  );
}

/** Instructions of an Agent: its prompt's first message, with variables. */
function Instructions({
  stepId,
  field,
  values,
  write,
}: {
  stepId: string;
  field: IDynamicFormItemSchema;
  values: Values;
  write: (values: Values) => void;
}) {
  const prompt = rowsOf(values[field.name]);
  const [first, ...rest] = prompt;
  return (
    <Field label={extractI18nObject(field.label)}>
      <TemplateField
        stepId={stepId}
        multiline
        value={str(first?.content)}
        ariaLabel={extractI18nObject(field.label)}
        onChange={(content) =>
          write({
            [field.name]: [{ role: 'system', ...first, content }, ...rest],
          })
        }
      />
    </Field>
  );
}

/** An Agent that lives in this step. */
export function AgentForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const error = useFieldError(step.id);
  const [toolsOpen, setToolsOpen] = useState(false);
  // A runner installed from here is not in the loaded list yet.
  const [installed, setInstalled] = useState<PipelineConfigTab | null>(null);
  const schema = installed ?? resources.runners;
  const agent = record(config.agent);
  const latest = useRef(agent);
  latest.current = agent;
  const runner = str(record(agent.runner).id);
  const options =
    schema?.stages
      .find((stage) => stage.name === 'runner')
      ?.config.find((item) => item.name === 'id')?.options ?? [];
  const stage = schema?.stages.find((item) => item.name === runner);
  const groups = useMemo(() => groupRunnerFields(stage?.config ?? []), [stage]);
  const save = (patch: Values) => {
    latest.current = { ...latest.current, ...patch };
    set({ agent: latest.current });
  };
  const read = () => record(record(latest.current.runner_config)[runner]);
  const write = (next: Values) =>
    save({
      runner_config: {
        ...record(latest.current.runner_config),
        [runner]: next,
      },
    });
  const form = (items: IDynamicFormItemSchema[], name: string) =>
    items.length > 0 && (
      <SubsetForm
        key={`${step.id}:${runner}:${name}`}
        items={items}
        read={read}
        write={write}
        systemContext={{ prompt_library_kind: 'agent' }}
      />
    );
  const hostTools = names(agent.allowed_tools);
  const platformTools = names(agent.allowed_platform_tools);
  const chosen = [
    ...hostTools,
    ...platformTools.map((name) => {
      const tool = resources.platformTools.find((item) => item.name === name);
      return tool ? extractI18nObject(tool.label) : name;
    }),
  ];
  const fields = rowsOf(config.fields);
  const structured = fields.length > 0;
  const more = [
    ...groups.retrieval,
    ...groups.basic,
    ...groups.context,
    ...groups.runtime,
    ...groups.sandbox,
    ...groups.advanced,
  ];
  return (
    <>
      <Field label={t('workflows.agent.input')} error={error('input')}>
        <TemplateField
          stepId={step.id}
          multiline
          value={str(config.input)}
          onChange={(value) => set({ input: value })}
          ariaLabel={t('workflows.agent.input')}
        />
      </Field>
      <Field
        label={t('workflows.agent.runner')}
        hint={stage?.description ? extractI18nObject(stage.description) : ''}
        error={error('agent')}
      >
        <RunnerSelect
          options={options}
          label={t('workflows.agent.runner')}
          value={runner}
          installScope={`workflow-step:${step.id}`}
          onInstalled={(item) => setInstalled(item.configTab)}
          onValueChange={(id) => {
            const next = schema?.stages.find((item) => item.name === id);
            const configs = record(latest.current.runner_config);
            save({
              runner: { ...record(latest.current.runner), id },
              runner_config: {
                ...configs,
                [id]: configs[id] ?? getDefaultValues(next?.config ?? []),
              },
            });
          }}
        />
      </Field>
      {stage && (
        <>
          {form(groups.model, 'model')}
          {groups.prompt.map((field) => (
            <Instructions
              key={field.name}
              stepId={step.id}
              field={field}
              values={read()}
              write={(patch) => write({ ...read(), ...patch })}
            />
          ))}
          <Field
            label={t('workflows.agent.tools')}
            hint={t('workflows.agent.toolsHint')}
            action={
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-7"
                onClick={() => setToolsOpen(true)}
              >
                <Wrench className="size-3.5" />
                {t('workflows.agent.chooseTools')}
              </Button>
            }
          >
            <div className="flex flex-wrap gap-1.5" data-testid="agent-tools">
              {chosen.map((name) => (
                <Badge key={name} variant="secondary" className="font-normal">
                  {name}
                </Badge>
              ))}
              {!chosen.length && (
                <span className="text-sm text-muted-foreground">
                  {t('workflows.agent.noTools')}
                </span>
              )}
            </div>
          </Field>
          {form(groups.knowledge, 'knowledge')}
        </>
      )}
      <SwitchRow
        title={t('workflows.agent.history')}
        hint={t('workflows.agent.historyHint')}
        checked={config.use_history !== false}
        onChange={(checked) => set({ use_history: checked })}
      />
      {!structured && (
        <Deliver
          value={str(config.deliver) || 'collect'}
          onChange={(deliver) => set({ deliver })}
        />
      )}
      <Field
        label={t('workflows.agent.fields')}
        hint={t('workflows.agent.fieldsHint')}
        error={error('fields')}
      >
        <FieldsEditor
          fields={fields}
          minRows={0}
          onChange={(next) => set({ fields: next })}
        />
      </Field>
      {stage && more.length > 0 && (
        <Advanced label={t('workflows.agent.more')}>
          {form(more, 'more')}
        </Advanced>
      )}
      <Sheet open={toolsOpen} onOpenChange={setToolsOpen}>
        <SheetContent className="w-full overflow-y-auto sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle>{t('workflows.agent.tools')}</SheetTitle>
            <SheetDescription>
              {t('workflows.agent.toolsHint')}
            </SheetDescription>
          </SheetHeader>
          <div className="px-4 pb-6">
            <AgentApiToolPicker
              platformTools={resources.platformTools}
              platformValue={platformTools}
              onPlatformChange={(value) =>
                save({ allowed_platform_tools: value })
              }
              hostTools={resources.tools}
              hostValue={hostTools}
              onHostChange={(value) => save({ allowed_tools: value })}
              scopes={RUNNER_SCOPES}
            />
          </div>
        </SheetContent>
      </Sheet>
    </>
  );
}

/** Run an existing processor and continue with its answer. */
export function CallForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const { resources, workflowId } = useEditor();
  const error = useFieldError(step.id);
  const kind = str(config.target_type);
  const processors = (wanted: string, type: string) =>
    resources.processors
      .filter((item) => item.kind === wanted && item.uuid)
      .map((item) => ({
        value: `${type}:${item.uuid}`,
        kind: item.kind,
        name: item.name,
        emoji: item.emoji,
      }));
  return (
    <>
      <Field
        label={t('workflows.call.target')}
        hint={
          config.deliver === 'dispatch'
            ? undefined
            : t('workflows.call.targetHint')
        }
        error={error('target_uuid')}
      >
        <ProcessorSelect
          value={config.target_uuid ? `${kind}:${str(config.target_uuid)}` : ''}
          invalid={Boolean(error('target_uuid'))}
          placeholder={t('workflows.handoff.pick')}
          onChange={(next) => {
            const [type, ...rest] = next.split(':');
            set({
              target_type: type,
              target_uuid: rest.join(':'),
              ...(type !== 'agent' && config.deliver === 'dispatch'
                ? { deliver: 'reply', artifact_ids: undefined }
                : {}),
            });
          }}
          groups={[
            {
              heading: t('workflows.handoff.agent'),
              items: processors('agent', 'agent'),
            },
            {
              heading: t('workflows.handoff.chat'),
              items: processors('pipeline', 'chat'),
            },
            {
              heading: t('workflows.handoff.workflow'),
              items: resources.workflows
                .filter((item) => item.uuid !== workflowId)
                .map((item) => ({
                  value: `workflow:${item.uuid}`,
                  kind: 'workflow' as const,
                  name: item.name,
                  emoji: item.emoji,
                })),
            },
            {
              heading: t('workflows.call.plugin'),
              items: processors('event_processor', 'event_processor'),
            },
          ]}
        />
      </Field>
      {kind === 'event_processor' ? (
        <p className="text-xs text-muted-foreground">
          {t('workflows.call.pluginHint')}
        </p>
      ) : (
        <>
          <Field
            label={t('workflows.call.text')}
            hint={t('workflows.call.textHint')}
          >
            <TemplateField
              stepId={step.id}
              multiline
              value={str(config.text)}
              onChange={(text) => set({ text })}
              placeholder={t('workflows.handoff.textPlaceholder')}
              ariaLabel={t('workflows.call.text')}
            />
          </Field>
          <Deliver
            value={str(config.deliver) || 'reply'}
            canDispatch={kind === 'agent'}
            onChange={(deliver) =>
              set({
                deliver,
                ...(deliver === 'dispatch' ? {} : { artifact_ids: undefined }),
              })
            }
          />
          {kind === 'agent' && config.deliver === 'dispatch' && (
            <Field
              label={t('workflows.call.artifacts')}
              error={error('artifact_ids')}
            >
              <TemplateField
                stepId={step.id}
                value={
                  Array.isArray(config.artifact_ids)
                    ? config.artifact_ids.join(', ')
                    : str(config.artifact_ids)
                }
                placeholder="{{ trigger.payload.artifact_ids }}"
                ariaLabel={t('workflows.call.artifacts')}
                onChange={(artifact_ids) => set({ artifact_ids })}
              />
            </Field>
          )}
        </>
      )}
    </>
  );
}

export function ReceiptForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  return (
    <>
      <Field
        label={t('workflows.outputs.request_id')}
        error={error('request_id')}
      >
        <TemplateField
          stepId={step.id}
          value={str(config.request_id)}
          placeholder="{{ analyze.request_id }}"
          ariaLabel={t('workflows.outputs.request_id')}
          onChange={(request_id) => set({ request_id })}
        />
      </Field>
      <Field label={t('workflows.steps.agent_receipt')}>
        <OptionSelect
          value={str(config.action) || 'query'}
          ariaLabel={t('workflows.steps.agent_receipt')}
          onChange={(action) => set({ action })}
          options={['query', 'cancel'].map((value) => ({
            value,
            label: t(`workflows.call.${value}`),
          }))}
        />
      </Field>
    </>
  );
}

/** One tool of a plugin or MCP server, with its parameters as fields. */
export function ToolForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const { resources } = useEditor();
  const error = useFieldError(step.id);
  const params = record(config.params);
  const tool = resources.tools.find(
    (item) =>
      item.name === config.tool &&
      (!config.source || item.source === config.source) &&
      (!config.source_id || item.source_id === config.source_id),
  );
  const schema = (tool?.parameters ?? {}) as ParamSchema;
  const choose = (next: PluginTool) =>
    set({
      tool: next.name,
      source: next.source,
      source_id: next.source_id,
      params: Object.fromEntries(
        Object.keys(
          (next.parameters as { properties?: object })?.properties ?? {},
        ).map((key) => [key, str(params[key])]),
      ),
    });
  return (
    <>
      <Field
        label={t('workflows.tool.tool')}
        hint={t('workflows.tool.toolHint')}
        error={error('tool')}
      >
        <ToolSelect
          tools={resources.tools}
          value={tool}
          missing={!tool && str(config.tool) ? str(config.tool) : undefined}
          onChange={choose}
        />
      </Field>
      {tool && (tool.human_desc || tool.description) && (
        <p className="-mt-2 text-xs whitespace-pre-line text-muted-foreground">
          {tool.human_desc || tool.description}
        </p>
      )}
      <ParamFields
        stepId={step.id}
        schema={schema}
        params={params}
        onChange={(next) => set({ params: next })}
      />
    </>
  );
}
