import { lazy, Suspense, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Textarea } from '@/components/ui/textarea';
import { Button } from '@/components/ui/button';

const InstructionPreview = lazy(() => import('./InstructionPreview'));

/** The dynamic form owns the only copy of the text, including unsaved edits. */
export default function InstructionEditor({
  value,
  onChange,
  onBlur,
}: {
  value: string;
  onChange: (text: string) => void;
  onBlur: () => void;
}) {
  const { t } = useTranslation();
  const [preview, setPreview] = useState(false);
  return (
    <div
      className="min-w-0 overflow-hidden rounded-(--lb-radius-button) border border-input bg-card"
      data-testid="agent-instructions"
    >
      <div className="flex flex-wrap items-center gap-1 border-b bg-muted/60 px-2 py-1.5">
        <span className="mr-auto pl-1 text-xs text-muted-foreground">
          Markdown
        </span>
        {[false, true].map((readOnly) => (
          <Button
            key={String(readOnly)}
            type="button"
            size="sm"
            variant={preview === readOnly ? 'secondary' : 'ghost'}
            className="h-7 px-2 text-xs aria-pressed:bg-background aria-pressed:text-(--lb-link)"
            aria-pressed={preview === readOnly}
            onClick={() => setPreview(readOnly)}
          >
            {readOnly ? t('agents.instructionsPreview') : t('common.edit')}
          </Button>
        ))}
      </div>
      {preview ? (
        <div
          role="region"
          aria-label={t('agents.instructionsPreview')}
          tabIndex={0}
          className="max-h-[55vh] min-h-40 overflow-auto p-3 text-sm leading-relaxed [overflow-wrap:anywhere]"
        >
          {value.trim() ? (
            <Suspense fallback={<span>{t('common.loading')}</span>}>
              <InstructionPreview value={value} />
            </Suspense>
          ) : (
            <span className="text-muted-foreground">
              {t('agents.instructionsEmpty')}
            </span>
          )}
        </div>
      ) : (
        <Textarea
          value={value}
          aria-label={t('agents.instructionsTitle')}
          placeholder={t('agents.instructionsPlaceholder')}
          className="min-h-40 w-full resize-y rounded-none border-0 bg-card p-3 text-sm leading-relaxed shadow-none focus-visible:ring-inset"
          onChange={(event) => onChange(event.target.value)}
          onBlur={onBlur}
        />
      )}
    </div>
  );
}
