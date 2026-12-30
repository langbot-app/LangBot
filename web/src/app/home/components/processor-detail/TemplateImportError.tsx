import { ArrowLeft, Link2Off, RefreshCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui/button';

export default function TemplateImportError({
  title,
  description,
  onRetry,
}: {
  title: string;
  description: string;
  onRetry?: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="grid h-full w-full place-items-center overflow-y-auto px-3 py-6">
      <section className="w-full max-w-md space-y-4 rounded-(--lb-radius-card) border border-border/70 bg-card p-5 sm:p-6">
        <div className="flex items-start gap-3" role="alert">
          <span className="grid size-10 shrink-0 place-items-center rounded-(--lb-radius-button) bg-muted text-muted-foreground">
            <Link2Off className="size-5" aria-hidden />
          </span>
          <div className="min-w-0 space-y-1 wrap-anywhere">
            <h1 className="text-base font-semibold">{title}</h1>
            <p className="text-sm leading-relaxed text-muted-foreground">
              {description}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap gap-2 sm:pl-13">
          <Button
            asChild
            variant={onRetry ? 'outline' : 'default'}
            className="h-auto min-h-10 max-w-full whitespace-normal"
          >
            <Link to="/home/agents" replace>
              <ArrowLeft />
              {t('processorWorkbench.backToProcessors')}
            </Link>
          </Button>
          {onRetry && (
            <Button onClick={onRetry}>
              <RefreshCw />
              {t('common.retry')}
            </Button>
          )}
        </div>
      </section>
    </div>
  );
}
