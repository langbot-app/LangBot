import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronRight, Copy, SquareTerminal } from 'lucide-react';
import { toast } from 'sonner';
import { getIntegrationEndpoints } from '@/app/infra/http/backendUrl';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { setupCommand, type SetupMethod } from './runtimePairing';

export default function SetupGuide({ onManual }: { onManual: () => void }) {
  const { t } = useTranslation();
  const [method, setMethod] = useState<SetupMethod>(() =>
    /Windows/i.test(navigator.userAgent) ? 'windows' : 'unix',
  );
  const [url, setUrl] = useState(() => getIntegrationEndpoints().cliEndpoint);
  const [headless, setHeadless] = useState(false);
  const [foreground, setForeground] = useState(false);
  const [copied, setCopied] = useState('');
  const command = setupCommand(url, method, headless, foreground);

  const [advanced, setAdvanced] = useState(!command);

  async function copy() {
    if (!command) return;
    try {
      await navigator.clipboard.writeText(command);
      setCopied(command);
    } catch {
      toast.error(t('common.copyFailed'));
    }
  }

  return (
    <section
      id="runtime-setup"
      className="min-w-0 rounded-xl border bg-card p-4 shadow-xs sm:p-6"
    >
      <div className="mb-5 flex items-start gap-3">
        <div className="grid size-10 shrink-0 place-items-center rounded-lg bg-blue-500/10 text-blue-500">
          <SquareTerminal className="size-5" />
        </div>
        <div>
          <h2 className="font-semibold">{t('runtimeMachines.setup')}</h2>
          <p className="mt-1 text-sm text-muted-foreground">
            {t('runtimeMachines.setupHint')}
          </p>
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-1 rounded-lg bg-muted p-1">
          {(['unix', 'windows', 'installed'] as const).map((item) => (
            <Button
              key={item}
              size="sm"
              variant="ghost"
              aria-pressed={method === item}
              className="h-7 text-xs text-muted-foreground aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-xs"
              onClick={() => setMethod(item)}
            >
              {item === 'unix'
                ? 'macOS / Linux'
                : item === 'windows'
                  ? 'PowerShell'
                  : t('runtimeMachines.installed')}
            </Button>
          ))}
        </div>
        <label className="inline-flex items-center gap-2 text-sm">
          <Switch
            checked={headless}
            onCheckedChange={setHeadless}
            data-testid="runtime-headless"
          />
          {t('runtimeMachines.headless')}
        </label>
      </div>
      {command && (
        <div className="mt-3 flex flex-wrap items-center gap-4 rounded-lg border bg-muted/40 p-3.5">
          <code
            data-testid="runtime-setup-command"
            className="min-w-0 flex-1 basis-96 select-all text-sm leading-6 [overflow-wrap:anywhere]"
            dir="ltr"
          >
            {command}
          </code>
          <Button size="sm" onClick={() => void copy()}>
            {copied === command ? <Check /> : <Copy />}
            {t(
              copied === command
                ? 'common.copySuccess'
                : 'runtimeMachines.copy',
            )}
          </Button>
        </div>
      )}
      <p className="my-3 text-sm text-muted-foreground" aria-live="polite">
        {t(
          headless ? 'runtimeMachines.otherBrowser' : 'runtimeMachines.browser',
        )}
      </p>
      <details
        className="group text-sm"
        open={advanced}
        onToggle={(e) => setAdvanced(e.currentTarget.open)}
      >
        <summary className="inline-flex cursor-pointer list-none items-center gap-1 text-muted-foreground hover:text-foreground">
          <ChevronRight className="size-4 group-open:rotate-90" />
          {t('common.advancedSettings')}
        </summary>
        <div className="mt-3 grid gap-3 border-t pt-4">
          <label className="grid gap-1.5">
            {t('runtimeMachines.url')}
            <Input
              type="url"
              dir="ltr"
              spellCheck={false}
              autoComplete="off"
              value={url}
              onChange={(event) => setUrl(event.target.value)}
              aria-invalid={!command}
            />
          </label>
          <p
            className={
              command
                ? 'text-xs text-muted-foreground'
                : 'text-xs text-destructive'
            }
          >
            {t('runtimeMachines.urlHint')}
          </p>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2">
              <Switch checked={foreground} onCheckedChange={setForeground} />
              {t('runtimeMachines.foreground')}
            </label>
            <Button size="sm" variant="outline" onClick={onManual}>
              {t('runtimeMachines.manual')}
            </Button>
          </div>
        </div>
      </details>
    </section>
  );
}
