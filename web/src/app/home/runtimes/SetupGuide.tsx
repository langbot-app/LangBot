import { Fragment, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, ChevronRight, Copy } from 'lucide-react';
import { toast } from 'sonner';
import { getIntegrationEndpoints } from '@/app/infra/http/backendUrl';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { setupCommand, type SetupMethod } from './runtimePairing';

const disclosure =
  'inline-flex cursor-pointer list-none items-center gap-1 text-sm text-muted-foreground hover:text-foreground';

export default function SetupGuide({ onManual }: { onManual: () => void }) {
  const { t } = useTranslation();
  const [method, setMethod] = useState<SetupMethod>(() =>
    /Windows/i.test(navigator.userAgent) ? 'windows' : 'unix',
  );
  const [url, setUrl] = useState(() => getIntegrationEndpoints().cliEndpoint);
  const [foreground, setForeground] = useState(false);
  const [copied, setCopied] = useState('');
  const primary = setupCommand(url, method, false, foreground);
  const headless = setupCommand(url, method, true, foreground);
  const [advanced, setAdvanced] = useState(!primary);

  async function copy(command: string) {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(command);
    } catch {
      toast.error(t('common.copyFailed'));
    }
  }

  function commandLine(kind: 'setup' | 'headless', command: string) {
    const label = t(
      copied === command ? 'common.copySuccess' : 'runtimeMachines.copy',
    );
    return (
      <div className="flex min-w-0 items-center gap-3 rounded-lg bg-muted/60 py-2.5 pl-4 pr-2.5">
        <code
          data-testid={'runtime-' + kind + '-command'}
          className="min-w-0 flex-1 select-all text-xs leading-6 sm:text-sm sm:leading-6"
          dir="ltr"
        >
          {command.split(' ').map((argument, index) => (
            <Fragment key={index}>
              {index > 0 && ' '}
              <span
                className={
                  /^"?https?:\/\//.test(argument)
                    ? 'inline-block w-max max-w-full align-top [overflow-wrap:anywhere]'
                    : 'whitespace-nowrap'
                }
              >
                {argument}
              </span>
            </Fragment>
          ))}
        </code>
        <Button
          size="icon"
          variant="ghost"
          data-testid={'runtime-copy-' + kind}
          title={label}
          aria-label={label}
          onClick={() => void copy(command)}
        >
          {copied === command ? (
            <Check className="text-emerald-600" />
          ) : (
            <Copy />
          )}
        </Button>
      </div>
    );
  }

  return (
    <section
      id="runtime-setup"
      aria-label={t('runtimeMachines.connect')}
      className="min-w-0 space-y-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-medium">{t('runtimeMachines.connect')}</h2>
        <label className="relative inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
          <select
            data-testid="runtime-platform"
            aria-label={t('runtimeMachines.platform')}
            value={method}
            onChange={(e) =>
              setMethod(e.target.value === 'windows' ? 'windows' : 'unix')
            }
            className="cursor-pointer appearance-none rounded-sm bg-transparent py-1 pr-5 text-right [field-sizing:content] focus-visible:ring-2 focus-visible:ring-ring"
          >
            <option value="unix">macOS / Linux</option>
            <option value="windows">Windows · PowerShell</option>
          </select>
          <ChevronDown className="pointer-events-none absolute right-0 size-4" />
        </label>
      </div>
      {primary && commandLine('setup', primary)}
      {headless && (
        <details className="group space-y-2">
          <summary data-testid="runtime-headless" className={disclosure}>
            <ChevronRight className="size-4 group-open:rotate-90" />
            {t('runtimeMachines.headless')}
          </summary>
          {commandLine('headless', headless)}
        </details>
      )}
      <details
        className="group space-y-2"
        open={advanced}
        onToggle={(e) => setAdvanced(e.currentTarget.open)}
      >
        <summary className={disclosure}>
          <ChevronRight className="size-4 group-open:rotate-90" />
          {t('common.advancedSettings')}
        </summary>
        <div className="grid max-w-xl gap-3 text-sm">
          <label className="grid gap-1.5">
            {t('runtimeMachines.url')}
            <Input
              type="url"
              dir="ltr"
              spellCheck={false}
              autoComplete="off"
              value={url}
              onChange={(event) => setUrl(event.target.value)}
              aria-invalid={!primary}
            />
          </label>
          {!primary && (
            <p role="alert" className="text-xs text-destructive">
              {t('runtimeMachines.urlHint')}
            </p>
          )}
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
