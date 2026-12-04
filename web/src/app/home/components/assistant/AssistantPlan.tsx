import { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import type { SetupPlan } from './types';

export default function AssistantPlan({
  plan,
  busy,
  onContinue,
  onRevise,
}: {
  plan: SetupPlan;
  busy: boolean;
  onContinue: (choices: Record<string, string>) => void;
  onRevise: () => void;
}) {
  const { t } = useTranslation();
  const id = useId();
  const [selected, setSelected] = useState<Record<string, string>>(() =>
    Object.fromEntries(plan.fields.map((field) => [field.key, field.selected])),
  );
  const choose = (key: string, value: string) =>
    setSelected((current) => ({ ...current, [key]: value }));

  return (
    <Card className="gap-4 rounded-xl py-4 shadow-none">
      <CardHeader className="gap-1 px-4">
        <CardTitle className="text-sm">{t('assistant.planTitle')}</CardTitle>
        <CardDescription className="break-words">
          {plan.summary}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4 px-4">
        {plan.fields.map((field) => {
          const label = `${id}-${field.key}`;
          const description = field.options.find(
            (option) => option.id === selected[field.key],
          )?.description;
          return (
            <div key={field.key} className="space-y-2">
              <Label id={label} className="leading-snug">
                {field.label}
              </Label>
              {field.control === 'select' ? (
                <>
                  <Select
                    value={selected[field.key]}
                    onValueChange={(value) => value && choose(field.key, value)}
                    disabled={busy}
                  >
                    <SelectTrigger
                      aria-labelledby={label}
                      className="w-full min-w-0 *:data-[slot=select-value]:min-w-0"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent className="max-w-[calc(100vw-2rem)]">
                      {field.options.map((option) => (
                        <SelectItem key={option.id} value={option.id}>
                          {option.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {description && (
                    <p className="text-xs text-muted-foreground">
                      {description}
                    </p>
                  )}
                </>
              ) : (
                <RadioGroup
                  aria-labelledby={label}
                  value={selected[field.key]}
                  disabled={busy}
                  onValueChange={(value) => choose(field.key, value)}
                  className="gap-2"
                >
                  {field.options.map((option) => (
                    <Label
                      key={option.id}
                      className="flex cursor-pointer items-start gap-3 rounded-lg border p-3 transition-colors hover:bg-accent/50 has-[[data-state=checked]]:border-primary has-[[data-state=checked]]:bg-primary/5 dark:has-[[data-state=checked]]:bg-primary/10 has-[:disabled]:cursor-not-allowed has-[:disabled]:opacity-60"
                    >
                      <RadioGroupItem
                        value={option.id}
                        aria-label={option.label}
                        className="mt-px"
                      />
                      <span className="grid min-w-0 gap-1 font-normal">
                        <span className="leading-snug font-medium break-words">
                          {option.label}
                        </span>
                        {option.description && (
                          <span className="text-xs leading-normal break-words text-muted-foreground">
                            {option.description}
                          </span>
                        )}
                      </span>
                    </Label>
                  ))}
                </RadioGroup>
              )}
            </div>
          );
        })}
      </CardContent>
      <CardFooter className="flex-wrap gap-2 px-4">
        <Button size="sm" disabled={busy} onClick={() => onContinue(selected)}>
          {t('assistant.continuePlan')}
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={onRevise}>
          {t('assistant.revisePlan')}
        </Button>
      </CardFooter>
    </Card>
  );
}
