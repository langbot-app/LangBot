import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Hourglass, Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';
import type {
  WorkflowTestAnswer,
  WorkflowTestQuestion,
} from '@/app/infra/entities/api';
import { OptionSelect } from './fields';

/** The buttons or form an ask step shows the tester, like a platform card would. */
export default function TestQuestion({
  question,
  busy,
  onAnswer,
}: {
  question: WorkflowTestQuestion;
  busy: boolean;
  onAnswer: (answer: Omit<WorkflowTestAnswer, 'interaction_id'>) => void;
}) {
  const { t } = useTranslation();
  const [values, setValues] = useState<Record<string, unknown>>({});
  const set = (id: string, value: unknown) =>
    setValues((current) => ({ ...current, [id]: value }));
  const missing = question.fields.some(
    (field) =>
      field.required &&
      field.type !== 'boolean' &&
      (values[field.id] === undefined || values[field.id] === ''),
  );

  return (
    <div
      data-testid="test-question"
      className="min-w-0 max-w-[85%] space-y-2.5 rounded-2xl rounded-tl-sm border border-primary/40 bg-card px-3.5 py-3 text-sm"
    >
      <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
        {busy ? (
          <Loader2 className="size-3.5 animate-spin" />
        ) : (
          <Hourglass className="size-3.5" />
        )}
        {t('workflows.test.questionWaiting')}
      </p>
      {question.kind === 'choice' ? (
        <div className="flex min-w-0 flex-wrap gap-2">
          {question.actions.map((action) => (
            <Button
              key={action.id}
              type="button"
              size="sm"
              className="h-auto max-w-full shrink whitespace-normal break-words text-left [overflow-wrap:anywhere]"
              disabled={busy}
              variant={
                action.style === 'danger'
                  ? 'destructive'
                  : action.style === 'primary'
                    ? 'default'
                    : 'outline'
              }
              onClick={() => onAnswer({ action_id: action.id })}
            >
              {action.label}
            </Button>
          ))}
        </div>
      ) : (
        <form
          className="space-y-2.5"
          onSubmit={(event) => {
            event.preventDefault();
            if (!missing && !busy)
              onAnswer({
                values: Object.fromEntries(
                  question.fields.map((field) => [
                    field.id,
                    field.type === 'boolean'
                      ? values[field.id] === true
                      : (values[field.id] ?? ''),
                  ]),
                ),
              });
          }}
        >
          {question.fields.map((field) => {
            const id = `test-question-${question.interaction_id}-${field.id}`;
            const label = (
              <Label htmlFor={id} className="text-xs">
                {field.label}
                {field.required && (
                  <span className="text-destructive" aria-hidden>
                    *
                  </span>
                )}
              </Label>
            );
            if (field.type === 'boolean')
              return (
                <div key={field.id} className="flex items-center gap-2">
                  <Switch
                    id={id}
                    checked={values[field.id] === true}
                    onCheckedChange={(checked) => set(field.id, checked)}
                  />
                  {label}
                </div>
              );
            return (
              <div key={field.id} className="space-y-1">
                {label}
                {field.type === 'select' ? (
                  <OptionSelect
                    value={String(values[field.id] ?? '')}
                    onChange={(value) => set(field.id, value)}
                    ariaLabel={field.label}
                    placeholder={t('workflows.test.questionChoose')}
                    className="h-8 text-sm"
                    options={(field.options ?? []).map((option) => ({
                      value: option.value,
                      label: option.label,
                    }))}
                  />
                ) : field.type === 'textarea' ? (
                  <Textarea
                    id={id}
                    rows={3}
                    value={String(values[field.id] ?? '')}
                    onChange={(event) => set(field.id, event.target.value)}
                  />
                ) : (
                  <Input
                    id={id}
                    className="h-8"
                    type={field.type === 'number' ? 'number' : 'text'}
                    value={String(values[field.id] ?? '')}
                    onChange={(event) => set(field.id, event.target.value)}
                  />
                )}
              </div>
            );
          })}
          <Button type="submit" size="sm" disabled={busy || missing}>
            {t('workflows.test.questionAnswer')}
          </Button>
        </form>
      )}
    </div>
  );
}
