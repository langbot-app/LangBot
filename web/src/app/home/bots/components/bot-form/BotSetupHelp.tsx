import { useTranslation } from 'react-i18next';
import { ArrowUpRight, Sparkles } from 'lucide-react';
import { useCurrentWorkspace, userInfo } from '@/app/infra/http';
import { askAssistant } from '@/app/home/components/assistant/assistant-bridge';
/** Leave the request in the composer. Never include field values, keys or logs. */
export function BotSetupHelp({
  platform,
  docs,
  enabled,
}: {
  platform: string;
  docs?: string | null;
  enabled?: boolean;
}) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const canAsk =
    workspace?.permissions.includes('runtime.operate') &&
    userInfo?.account_uuid;
  if (!platform || (!docs && !canAsk)) return null;

  return (
    <div className="flex flex-wrap items-center gap-x-4 text-sm font-medium text-[var(--lb-link)]">
      {docs && (
        <a
          href={docs}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex min-h-8 items-center gap-1 hover:underline"
        >
          {t('bots.viewAdapterDocs')}
          <ArrowUpRight className="size-4" aria-hidden />
        </a>
      )}
      {canAsk && (
        <button
          type="button"
          className="inline-flex min-h-8 cursor-pointer items-center gap-1.5 text-left hover:underline"
          onClick={() =>
            askAssistant(
              t(enabled ? 'botUx.checkRequest' : 'botUx.setupRequest', {
                platform,
              }),
            )
          }
        >
          <Sparkles className="size-4 shrink-0" aria-hidden />
          {t(enabled ? 'botUx.troubleshoot' : 'botUx.help')}
        </button>
      )}
    </div>
  );
}
