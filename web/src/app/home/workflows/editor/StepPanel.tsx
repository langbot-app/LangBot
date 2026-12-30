import { useTranslation } from 'react-i18next';
import { Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ClearableInput } from '@/components/ui/clearable-input';
import { cn } from '@/lib/utils';
import { STEP_META } from '../lib/catalog';
import {
  pruneBranches,
  removeSteps,
  startsOf,
  stepById,
  updateStep,
  withContent,
} from '../lib/flow';
import { startColor } from '../lib/ports';
import { useEditor } from './EditorContext';
import {
  ClassifyForm,
  ConditionForm,
  ExtractForm,
  FailureOptions,
  HandoffForm,
  HttpForm,
  LlmForm,
  OutputsPreview,
  RememberForm,
  ReplyForm,
  SendForm,
  type FormProps,
} from './forms';
import {
  AsrForm,
  ConvertForm,
  Attachments,
  CodeForm,
  HistoryForm,
  KnowledgeForm,
  RandomForm,
  TtsForm,
} from './forms-more';
import { PlatformForm } from './PlatformForm';
import { DelayForm, LoopForm, TableForm } from './forms-flow';
import { AgentForm, CallForm, ToolForm } from './forms-agent';
import AskForm from './AskForm';
import EventActions from './EventActions';
import OperationForm from './OperationForm';
import { SetForm, TransformForm } from './forms-values';
import { startIcon, useFieldLabel, useStepTitle } from './summary';
import TriggerForm from './TriggerForm';
import { ValueList } from './values';
import VariableSources from './VariableSources';
import { branchValue, useOutputLabel } from './variables';

const FORMS: Partial<Record<string, (props: FormProps) => React.ReactNode>> = {
  agent: AgentForm,
  call: CallForm,
  tool: ToolForm,
  operation: OperationForm,
  ask: AskForm,
  llm: LlmForm,
  classify: ClassifyForm,
  extract: ExtractForm,
  condition: ConditionForm,
  remember: RememberForm,
  set: SetForm,
  transform: TransformForm,
  reply: ReplyForm,
  send: SendForm,
  http: HttpForm,
  handoff: HandoffForm,
  knowledge: KnowledgeForm,
  random: RandomForm,
  history: HistoryForm,
  code: CodeForm,
  tts: TtsForm,
  asr: AsrForm,
  convert: ConvertForm,
  platform: PlatformForm,
  loop: LoopForm,
  delay: DelayForm,
  table: TableForm,
};

export default function StepPanel({ id }: { id: string }) {
  const { t } = useTranslation();
  const { graph, setGraph, select, lastRun, readOnly } = useEditor();
  const title = useStepTitle();
  const fieldLabel = useFieldLabel();
  const outputLabel = useOutputLabel();
  const step = stepById(graph, id);
  if (!step) return null;
  const meta = STEP_META[step.type];
  const isStart = step.type === 'start';
  const Icon = isStart ? startIcon(step) : meta?.icon;
  const color = startColor(graph, id);
  const Form = FORMS[step.type];
  const run = lastRun[id];

  const set = (patch: Record<string, unknown>) =>
    setGraph(
      (current) => {
        const target = stepById(current, id);
        if (!target) return current;
        let config: Record<string, unknown> = { ...target.config, ...patch };
        if (target.type === 'start')
          config = Object.fromEntries(
            Object.entries(config).filter(([, value]) => value !== undefined),
          );
        config = withContent(target, config);
        let next = updateStep(current, id, { config });
        const branching = STEP_META[target.type]?.branching;
        if (branching && branching in patch) {
          const ids = ((config[branching] as { id?: string }[]) ?? [])
            .map((row) => String(row.id ?? ''))
            .concat('else');
          next = pruneBranches(next, id, ids);
        }
        return next;
      },
      // Only keystrokes undo as one; picking or clearing is its own change.
      window.event instanceof InputEvent
        ? `${id}:${Object.keys(patch).join()}`
        : undefined,
    );

  const remove = () => {
    setGraph((current) => removeSteps(current, [id]));
    select(null);
  };

  return (
    <aside
      data-testid="step-panel"
      className="flex h-full flex-col"
      onClick={(event) => event.stopPropagation()}
    >
      <div className="flex shrink-0 items-start gap-2.5 px-4 pt-4 pb-2">
        {Icon && (
          <span
            className={cn(
              'mt-0.5 grid size-8 shrink-0 place-items-center rounded-lg',
              !isStart && meta.tone,
            )}
            style={
              isStart ? { color, backgroundColor: `${color}1f` } : undefined
            }
          >
            <Icon className="size-4" />
          </span>
        )}
        <div className="min-w-0 flex-1">
          <ClearableInput
            aria-label={t('workflows.form.stepName')}
            value={step.name}
            placeholder={title({ ...step, name: '' })}
            disabled={readOnly}
            // Beside the delete button, so only while typing.
            className="[&:not(:focus-within)_button]:hidden"
            inputClassName="h-8 rounded-lg border-transparent bg-transparent px-1 text-sm font-semibold shadow-none hover:border-input hover:bg-card focus-visible:border-ring focus-visible:bg-card dark:bg-transparent dark:focus-visible:bg-card"
            onChange={(event) =>
              setGraph(
                (current) =>
                  updateStep(current, id, { name: event.target.value }),
                `${id}:name`,
              )
            }
          />
          <p className="px-1 pt-0.5 text-xs leading-relaxed text-muted-foreground">
            {t(`workflows.steps.${step.type}`)} ·{' '}
            {t(`workflows.stepDesc.${step.type}`)}
          </p>
        </div>
        {!readOnly && !(isStart && startsOf(graph).length === 1) && (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-8 text-muted-foreground hover:text-destructive"
            aria-label={t('workflows.form.deleteStep')}
            onClick={remove}
          >
            <Trash2 className="size-4" />
          </Button>
        )}
      </div>
      <fieldset
        key={id}
        disabled={readOnly}
        className="min-h-0 min-w-0 flex-1 space-y-5 overflow-y-auto overscroll-contain px-4 pt-3 pb-5"
      >
        {isStart ? (
          <>
            <TriggerForm step={step} config={step.config} set={set} />
            {!readOnly && <EventActions step={step} />}
          </>
        ) : Form ? (
          <>
            <Form key={step.id} step={step} config={step.config} set={set} />
            {(step.type === 'reply' || step.type === 'send') && (
              <Attachments step={step} config={step.config} set={set} />
            )}
            <FailureOptions step={step} config={step.config} set={set} />
          </>
        ) : (
          <p className="text-sm text-muted-foreground">
            {t('workflows.form.unsupported')}
          </p>
        )}
        <VariableSources step={step} />
        <OutputsPreview step={step} />
        {run && (
          <div className="space-y-2 pt-5">
            <p className="text-sm font-medium">{t('workflows.form.lastRun')}</p>
            {run.error && (
              <p className="rounded-md border border-destructive/30 bg-destructive/5 p-2 text-xs text-destructive">
                {run.error}
              </p>
            )}
            {!isStart && (
              <ValueList
                title={t('workflows.form.runInputs')}
                values={run.inputs}
                label={(key) => fieldLabel(step, key)}
              />
            )}
            <ValueList
              title={t('workflows.form.runOutputs')}
              values={run.outputs}
              show={(key, value) => branchValue(step, key, value, t)}
              label={outputLabel}
            />
          </div>
        )}
      </fieldset>
    </aside>
  );
}
