import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Check,
  ChevronLeft,
  ChevronRight,
  LoaderCircle,
  MessageSquareText,
  Minus,
  X,
} from 'lucide-react';
import { backendClient } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import {
  CardAction,
  CardContent,
  CardFooter,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Progress } from '@/components/ui/progress';
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group';
import { Textarea } from '@/components/ui/textarea';
import { MoreSupportButton, PromptCard } from '../SupportPrompt';

type Survey = NonNullable<
  Awaited<ReturnType<typeof backendClient.getSurveyPending>>['survey']
>;

export default function SurveyWidget() {
  const [survey, setSurvey] = useState<Survey | null>(null);

  useEffect(() => {
    if (survey) return;
    let cancelled = false;
    const check = async () => {
      if (document.querySelector('[data-star-prompt]')) return;
      try {
        const { survey } = await backendClient.getSurveyPending();
        if (
          !cancelled &&
          survey?.questions?.length &&
          !document.querySelector('[data-star-prompt]')
        ) {
          setSurvey(survey);
        }
      } catch {
        // A pending survey is optional.
      }
    };

    let interval: number | undefined;
    const timer = window.setTimeout(() => {
      void check();
      interval = window.setInterval(check, 60_000);
    }, 5000);

    return () => {
      cancelled = true;
      clearTimeout(timer);
      clearInterval(interval);
    };
  }, [survey]);

  if (!survey) return null;
  return <SurveyCard survey={survey} onClose={() => setSurvey(null)} />;
}

function SurveyCard({
  survey,
  onClose,
}: {
  survey: Survey;
  onClose: () => void;
}) {
  const { t, i18n } = useTranslation();
  const [currentStep, setCurrentStep] = useState(0);
  const [answers, setAnswers] = useState<Record<string, string | string[]>>({});
  const [otherInputs, setOtherInputs] = useState<Record<string, string>>({});
  const [status, setStatus] = useState<
    'editing' | 'submitting' | 'submitted' | 'error'
  >('editing');
  const [collapsed, setCollapsed] = useState(false);

  // Remote surveys may offer fewer languages than the WebUI.
  function text(copy?: Record<string, string>) {
    if (!copy) return '';
    const lang = i18n.resolvedLanguage || i18n.language;
    return (
      copy[lang.replace('-', '_')] ||
      copy[lang] ||
      (lang.startsWith('zh') && copy.zh_Hans) ||
      copy.en_US ||
      Object.values(copy)[0] ||
      ''
    );
  }

  const question = survey.questions[currentStep];
  const total = survey.questions.length;
  const last = currentStep === total - 1;
  const answer = answers[question.id];
  const selected = Array.isArray(answer) ? answer : [];
  const busy = status === 'submitting';
  const answered =
    typeof answer === 'string' ? !!answer.trim() : selected.length > 0;

  function setAnswer(value: string | string[]) {
    setAnswers((prev) => ({ ...prev, [question.id]: value }));
  }

  async function submit() {
    if (busy) return;
    setStatus('submitting');
    const finalAnswers = { ...answers };
    for (const [id, input] of Object.entries(otherInputs)) {
      if (!input.trim()) continue;
      const current = finalAnswers[id];
      if (Array.isArray(current)) {
        finalAnswers[id] = current.map((v) =>
          v === 'other' ? `other:${input}` : v,
        );
      } else if (current === 'other') {
        finalAnswers[id] = `other:${input}`;
      }
    }
    try {
      await backendClient.submitSurveyResponse(
        survey.survey_id,
        finalAnswers,
        true,
      );
      setStatus('submitted');
    } catch {
      setStatus('error');
    }
  }

  function dismiss() {
    if (status !== 'submitted') {
      void backendClient.dismissSurvey(survey.survey_id).catch(() => {});
    }
    onClose();
  }

  const close = (
    <Button
      variant="ghost"
      size="icon"
      className="size-8 text-muted-foreground"
      disabled={busy}
      aria-label={t('common.close')}
      onClick={dismiss}
    >
      <X />
    </Button>
  );

  if (status === 'submitted') {
    return (
      <PromptCard data-survey-widget aria-labelledby="survey-thanks">
        <CardHeader className="px-4">
          <CardTitle
            id="survey-thanks"
            role="status"
            className="flex items-center gap-2 text-base leading-snug text-balance"
          >
            <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-emerald-100 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-400">
              <Check className="size-5" />
            </span>
            {t('survey.thanks')}
          </CardTitle>
          <CardAction className="-mr-1.5">{close}</CardAction>
        </CardHeader>
        <CardFooter className="px-4">
          <MoreSupportButton onClick={onClose} />
        </CardFooter>
      </PromptCard>
    );
  }

  if (collapsed) {
    return (
      <Button
        data-survey-widget
        size="icon"
        className="absolute bottom-4 right-4 z-50 size-11 rounded-full shadow-lg"
        aria-label={t('survey.expand')}
        onClick={() => setCollapsed(false)}
      >
        <MessageSquareText className="size-5" />
      </Button>
    );
  }

  const single = question.type === 'single_select';
  const choices = question.options?.map((option) => {
    const checked = single
      ? answer === option.id
      : selected.includes(option.id);
    return (
      <div key={option.id}>
        <Label className="cursor-pointer rounded-lg border px-3 py-2.5 font-normal leading-snug transition-colors hover:bg-accent has-data-[state=checked]:border-primary/60 has-data-[state=checked]:bg-primary/5">
          {single ? (
            <RadioGroupItem value={option.id} />
          ) : (
            <Checkbox
              checked={checked}
              onCheckedChange={(value) =>
                setAnswer(
                  value
                    ? [...selected, option.id]
                    : selected.filter((id) => id !== option.id),
                )
              }
            />
          )}
          <span className="min-w-0 [overflow-wrap:anywhere]">
            {text(option.label)}
          </span>
        </Label>
        {option.has_input && checked && (
          <Input
            className="mt-1.5"
            placeholder={t('survey.specify')}
            aria-label={t('survey.specify')}
            value={otherInputs[question.id] || ''}
            onChange={(event) =>
              setOtherInputs({
                ...otherInputs,
                [question.id]: event.target.value,
              })
            }
          />
        )}
      </div>
    );
  });

  return (
    <PromptCard data-survey-widget aria-labelledby="survey-title">
      <CardHeader className="shrink-0 gap-2 px-4">
        <CardTitle
          id="survey-title"
          className="flex items-center gap-2 text-sm leading-snug"
        >
          <MessageSquareText className="size-4 shrink-0 text-primary" />
          <span className="line-clamp-2 [overflow-wrap:anywhere]">
            {text(survey.title)}
          </span>
        </CardTitle>
        <CardAction className="-mr-1.5 -my-1.5 row-span-1 flex">
          <Button
            aria-label={t('survey.collapse')}
            variant="ghost"
            size="icon"
            className="size-8 text-muted-foreground"
            disabled={busy}
            onClick={() => setCollapsed(true)}
          >
            <Minus />
          </Button>
          {close}
        </CardAction>
        <div className="col-span-full flex items-center gap-3">
          <Progress
            value={(100 * (currentStep + 1)) / total}
            className="h-1"
            aria-labelledby="survey-title"
          />
          <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
            {currentStep + 1} / {total}
          </span>
        </div>
      </CardHeader>
      <CardContent
        key={question.id}
        className="min-h-0 max-h-[55dvh] [overflow-y:auto] px-4 pb-1"
      >
        <h3
          id="survey-question"
          aria-live="polite"
          className="text-base font-semibold leading-snug [overflow-wrap:anywhere]"
        >
          {text(question.title)}
          {question.required && (
            <span
              className="ml-1 text-destructive"
              aria-label={t('common.required')}
            >
              *
            </span>
          )}
        </h3>
        {question.subtitle && (
          <p className="mt-1 text-sm text-muted-foreground [overflow-wrap:anywhere]">
            {text(question.subtitle)}
          </p>
        )}
        <fieldset
          disabled={busy}
          aria-labelledby="survey-question"
          className="mt-3 min-w-0 space-y-2"
        >
          {question.type === 'text' ? (
            <Textarea
              aria-labelledby="survey-question"
              required={question.required}
              className="min-h-24 resize-none"
              placeholder={text(question.placeholder)}
              maxLength={question.max_length || 500}
              value={typeof answer === 'string' ? answer : ''}
              onChange={(event) => setAnswer(event.target.value)}
            />
          ) : single ? (
            <RadioGroup
              className="gap-2"
              aria-labelledby="survey-question"
              required={question.required}
              value={typeof answer === 'string' ? answer : ''}
              onValueChange={setAnswer}
            >
              {choices}
            </RadioGroup>
          ) : (
            choices
          )}
        </fieldset>
        {status === 'error' && (
          <p role="alert" className="mt-2 text-sm text-destructive">
            {t('survey.error')}
          </p>
        )}
      </CardContent>
      <CardFooter className="shrink-0 flex-wrap gap-2 px-4">
        {currentStep > 0 && (
          <Button
            size="icon"
            variant="outline"
            className="size-8"
            aria-label={t('common.previous')}
            disabled={busy}
            onClick={() => {
              setStatus('editing');
              setCurrentStep(currentStep - 1);
            }}
          >
            <ChevronLeft />
          </Button>
        )}
        <div className="ml-auto flex flex-wrap justify-end gap-2">
          {!question.required && !last && !answered && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setCurrentStep(currentStep + 1)}
            >
              {t('survey.skip')}
            </Button>
          )}
          <Button
            size="sm"
            disabled={busy || (question.required && !answered)}
            onClick={last ? submit : () => setCurrentStep(currentStep + 1)}
          >
            {busy && <LoaderCircle className="animate-spin" />}
            {last ? t('common.submit') : t('common.next')}
            {!last && <ChevronRight />}
          </Button>
        </div>
      </CardFooter>
    </PromptCard>
  );
}
