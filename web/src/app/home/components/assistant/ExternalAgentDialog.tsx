import { useRef, useState, type ReactElement } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, KeyRound } from 'lucide-react';
import { getIntegrationEndpoints } from '@/app/infra/http/backendUrl';
import { copyToClipboard } from '@/app/utils/clipboard';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import { Textarea } from '@/components/ui/textarea';

export default function ExternalAgentDialog({
  children,
  onApiIntegration,
}: {
  children: ReactElement;
  onApiIntegration?: () => void;
}) {
  const { t } = useTranslation();
  const field = useRef<HTMLTextAreaElement>(null);
  const [result, setResult] = useState<'copied' | 'failed' | null>(null);
  const { cliEndpoint, mcpEndpoint } = getIntegrationEndpoints();
  const prompt = [
    t('assistant.externalAgent.intro'),
    t('assistant.externalAgent.mcp', { mcpEndpoint }),
    [
      t('assistant.externalAgent.cli'),
      `lbctl --endpoint ${cliEndpoint} whoami`,
    ].join('\n'),
    t('assistant.externalAgent.confirm'),
  ].join('\n\n');

  async function copy() {
    const copied = await copyToClipboard(prompt);
    setResult(copied ? 'copied' : 'failed');
    if (!copied) {
      field.current?.focus();
      field.current?.select();
    }
  }

  return (
    <Dialog onOpenChange={() => setResult(null)}>
      <DialogTrigger asChild>{children}</DialogTrigger>
      <DialogContent className="flex max-h-[90dvh] flex-col overflow-y-auto max-sm:p-4 sm:max-w-xl">
        <DialogHeader className="shrink-0 pr-6 text-left">
          <DialogTitle className="leading-snug">
            {t('assistant.externalAgent.title')}
          </DialogTitle>
          <DialogDescription>
            {t('assistant.externalAgent.hint')}
          </DialogDescription>
        </DialogHeader>
        <Textarea
          ref={field}
          aria-label={t('assistant.externalAgent.title')}
          readOnly
          value={prompt}
          rows={12}
          className="min-h-24 resize-none bg-muted/40 p-3 text-sm leading-relaxed shadow-none [field-sizing:content]"
        />
        {result === 'failed' && (
          <p role="alert" className="text-sm text-destructive">
            {t('common.copyFailed')}
          </p>
        )}
        <DialogFooter className="shrink-0 sm:flex-wrap sm:justify-between">
          {onApiIntegration && (
            <DialogClose asChild>
              <Button
                type="button"
                variant="outline"
                onClick={onApiIntegration}
              >
                <KeyRound />
                {t('common.apiIntegration')}
              </Button>
            </DialogClose>
          )}
          <Button type="button" className="sm:ml-auto" onClick={copy}>
            {result === 'copied' ? <Check /> : <Copy />}
            <span aria-live="polite">
              {result === 'copied'
                ? t('assistant.externalAgent.copied')
                : t('assistant.externalAgent.copy')}
            </span>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
