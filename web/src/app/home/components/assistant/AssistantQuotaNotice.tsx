import { ArrowUpRight, CircleAlert, RotateCw, Settings2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';

/**
 * Shown when a run stopped because the model had no quota left: says whose
 * balance ran out and offers the ways forward (top up, change model, retry).
 */
export default function AssistantQuotaNotice({
  langbotModels,
  topUpUrl,
  busy,
  onModelSettings,
  onRetry,
}: {
  /** The run used LangBot Models, so the balance is LangBot credits. */
  langbotModels: boolean;
  /** Where this member can add credits; absent when they cannot. */
  topUpUrl?: string;
  busy: boolean;
  onModelSettings: () => void;
  onRetry: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Alert className="px-3 py-2.5" data-testid="assistant-quota-notice">
      <CircleAlert />
      <AlertTitle>{t('assistant.quotaTitle')}</AlertTitle>
      <AlertDescription className="gap-2.5">
        <p className="leading-relaxed">
          {t(
            !langbotModels
              ? 'assistant.quotaOwnModel'
              : topUpUrl
                ? 'assistant.quotaLangBotModels'
                : 'assistant.quotaLangBotModelsMember',
          )}
        </p>
        <div className="flex flex-wrap gap-2">
          {langbotModels && topUpUrl && (
            <Button size="sm" asChild>
              <a href={topUpUrl} target="_blank" rel="noreferrer">
                {t('assistant.quotaTopUp')}
                <ArrowUpRight />
              </a>
            </Button>
          )}
          <Button size="sm" variant="outline" onClick={onModelSettings}>
            <Settings2 />
            {t('assistant.quotaModelSettings')}
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={onRetry}>
            <RotateCw />
            {t('assistant.retryRun')}
          </Button>
        </div>
      </AlertDescription>
    </Alert>
  );
}
