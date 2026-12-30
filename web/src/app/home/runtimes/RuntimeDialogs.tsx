import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy } from 'lucide-react';
import { toast } from 'sonner';
import { backendClient } from '@/app/infra/http';
import { getIntegrationEndpoints } from '@/app/infra/http/backendUrl';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  api,
  hasBindings,
  pairingCommand,
  pairingEndpoint,
  validName,
  type Pairing,
  type RuntimeMachine,
} from './runtimePairing';
import { RuntimeBindings } from './RuntimeCard';

type Settings = { name: string; shared: boolean };

function MachineFields({
  value,
  onChange,
  disabled,
}: {
  value: Settings;
  onChange: (value: Settings) => void;
  disabled: boolean;
}) {
  const { t } = useTranslation();
  return (
    <>
      <div className="space-y-1.5">
        <label htmlFor="runtime-name" className="text-sm font-medium">
          {t('common.name')}
        </label>
        <Input
          id="runtime-name"
          required
          autoComplete="off"
          value={value.name}
          aria-invalid={!!value.name && !validName(value.name)}
          disabled={disabled}
          onChange={(e) => onChange({ ...value, name: e.target.value })}
        />
        {!!value.name && !validName(value.name) && (
          <p role="alert" className="text-xs text-destructive">
            {t('runtimeMachines.nameHint')}
          </p>
        )}
      </div>
      <div className="space-y-1.5 rounded-lg border p-3">
        <div className="flex items-center justify-between gap-2">
          <label className="text-sm font-medium" htmlFor="runtime-share">
            {t('runtimeMachines.share')}
          </label>
          <Switch
            id="runtime-share"
            disabled={disabled}
            checked={value.shared}
            onCheckedChange={(shared) => onChange({ ...value, shared })}
          />
        </div>
        <p className="text-xs text-muted-foreground">
          {t(
            value.shared
              ? 'runtimeMachines.sharedHint'
              : 'runtimeMachines.privateHint',
          )}
        </p>
      </div>
    </>
  );
}

export function ManageDialog({
  workspaceUuid,
  item,
  kind,
  onClose,
  onSaved,
}: {
  workspaceUuid: string;
  item: RuntimeMachine;
  kind: 'edit' | 'revoke' | 'cancel';
  onClose: () => void;
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const [settings, setSettings] = useState<Settings>({
    name: item.name,
    shared: item.shared,
  });
  const [saving, setSaving] = useState(false);
  const editing = kind === 'edit';
  const cancel = kind === 'cancel';
  const blocked =
    editing && item.shared && !settings.shared && hasBindings(item);
  const allowed =
    item.manageable &&
    (cancel
      ? item.status === 'pending' || item.status === 'expired'
      : item.paired &&
        (item.status === 'offline' || item.status === 'online') &&
        (!editing || item.mine));

  async function submit() {
    if (!allowed || saving || blocked) return;
    setSaving(true);
    try {
      const id = encodeURIComponent(item.runtime_id);
      if (editing) {
        await backendClient.patch(
          api + '/' + id,
          { name: settings.name.trim(), shared: settings.shared },
          { workspaceUuid },
        );
      } else {
        await backendClient.delete(api + (cancel ? '/pair/' : '/') + id, {
          workspaceUuid,
        });
      }
      onSaved();
    } catch {
      toast.error(
        t(
          editing
            ? 'common.operationFailed'
            : cancel
              ? 'runtimeMachines.cancelFailed'
              : 'runtimeMachines.revokeFailed',
        ),
      );
    } finally {
      setSaving(false);
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !saving) onClose();
      }}
    >
      <DialogContent className="max-h-[90dvh] overflow-auto">
        <DialogHeader>
          <DialogTitle className="break-all">
            {editing
              ? t('common.edit') + ' · ' + item.name
              : cancel
                ? t('runtimeMachines.cancelPair')
                : t('runtimeMachines.revokeTitle', { id: item.name })}
          </DialogTitle>
          <DialogDescription>
            {t(
              editing
                ? 'runtimeMachines.trustHint'
                : cancel
                  ? 'runtimeMachines.cancelPairHint'
                  : 'runtimeMachines.revokeHint',
            )}
          </DialogDescription>
        </DialogHeader>
        {editing && (
          <MachineFields
            value={settings}
            onChange={setSettings}
            disabled={saving}
          />
        )}
        {!cancel && <RuntimeBindings item={item} />}
        {blocked && (
          <p role="alert" className="text-sm text-destructive">
            {t('runtimeMachines.inUse')}
          </p>
        )}
        <DialogFooter>
          <Button disabled={saving} variant="outline" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button
            disabled={
              saving ||
              !allowed ||
              blocked ||
              (editing && !validName(settings.name))
            }
            variant={editing ? 'default' : 'destructive'}
            onClick={() => void submit()}
          >
            {t(
              editing
                ? 'common.save'
                : cancel
                  ? 'runtimeMachines.cancelPair'
                  : 'runtimeMachines.revoke',
            )}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function PairDialog({
  workspaceUuid,
  items,
  onClose,
}: {
  workspaceUuid: string;
  items: RuntimeMachine[];
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [settings, setSettings] = useState<Settings>({
    name: '',
    shared: false,
  });
  const [url, setUrl] = useState(() => getIntegrationEndpoints().cliEndpoint);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(false);
  const [ticket, setTicket] = useState<{
    id: string;
    command: string;
    deadline: number;
  }>();
  const [remaining, setRemaining] = useState(0);
  const [expired, setExpired] = useState(false);
  const [copied, setCopied] = useState(false);
  const pendingId = useRef<string | null>(null);
  const mounted = useRef(false);
  const endpoint = pairingEndpoint(url);
  const paired =
    !!ticket &&
    items.some(
      (item) =>
        item.runtime_id === ticket.id &&
        item.paired &&
        (item.status === 'online' || item.status === 'offline'),
    );
  const cancelPending = useCallback(
    (id: string) => {
      // Cancelling a dialog can only invalidate an unused token.
      void backendClient
        .delete(api + '/pair/' + encodeURIComponent(id), { workspaceUuid })
        .catch(() => toast.error(t('runtimeMachines.cancelFailed')));
    },
    [workspaceUuid, t],
  );

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (pendingId.current) cancelPending(pendingId.current);
    };
  }, [cancelPending]);

  useEffect(() => {
    if (!paired) return;
    pendingId.current = null;
    toast.success(t('runtimeMachines.paired'));
    onClose();
  }, [paired, onClose, t]);

  useEffect(() => {
    if (!ticket) return;
    const { deadline } = ticket;
    function tick() {
      const seconds = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
      setRemaining(seconds);
      if (!seconds) {
        setTicket(undefined);
        setExpired(true);
        pendingId.current = null;
      }
    }
    tick();
    const timer = window.setInterval(tick, 1000);
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [ticket]);

  async function generate() {
    if (!endpoint || !validName(settings.name) || submitting) return;
    setSubmitting(true);
    setError(false);
    setExpired(false);
    setCopied(false);
    const start = Date.now();
    try {
      const result = await backendClient.post<Pairing>(
        api + '/pair',
        { name: settings.name.trim(), shared: settings.shared },
        { workspaceUuid },
      );
      if (
        typeof result.runtime_id !== 'string' ||
        !/^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/.test(result.runtime_id)
      )
        throw new Error();
      const command = pairingCommand(endpoint, result.code);
      if (
        !mounted.current ||
        !command ||
        !Number.isInteger(result.expires_in) ||
        result.expires_in <= 0
      ) {
        cancelPending(result.runtime_id);
        if (mounted.current) setError(true);
        return;
      }
      pendingId.current = result.runtime_id;
      setRemaining(result.expires_in);
      setTicket({
        id: result.runtime_id,
        command,
        deadline: start + result.expires_in * 1000,
      });
    } catch {
      if (mounted.current) setError(true);
    } finally {
      if (mounted.current) setSubmitting(false);
    }
  }

  async function copy() {
    if (!ticket || ticket.deadline <= Date.now()) return;
    try {
      await navigator.clipboard.writeText(ticket.command);
      setCopied(true);
    } catch {
      toast.error(t('common.copyFailed'));
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="max-h-[90dvh] overflow-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{t('runtimeMachines.pair')}</DialogTitle>
          <DialogDescription>
            {t('runtimeMachines.trustHint')}
          </DialogDescription>
        </DialogHeader>
        {ticket && !paired ? (
          <>
            <p className="break-words text-sm">
              {t('runtimeMachines.commandHint', { id: settings.name.trim() })}
            </p>
            <code
              data-testid="runtime-command"
              dir="ltr"
              className="min-w-0 select-all break-all rounded-md border bg-muted p-3 text-sm"
            >
              {ticket.command}
            </code>
            <p
              role="timer"
              className="text-xs tabular-nums text-muted-foreground"
            >
              {t('runtimeMachines.remaining', {
                time:
                  Math.floor(remaining / 60) +
                  ':' +
                  String(remaining % 60).padStart(2, '0'),
              })}
            </p>
            <p className="text-xs text-muted-foreground">
              {t('runtimeMachines.choose')}
            </p>
            <DialogFooter>
              <Button variant="outline" onClick={onClose}>
                {t('runtimeMachines.cancelPair')}
              </Button>
              <Button onClick={() => void copy()}>
                {copied ? <Check /> : <Copy />}
                {t(copied ? 'common.copySuccess' : 'runtimeMachines.copy')}
              </Button>
            </DialogFooter>
          </>
        ) : (
          <form
            className="min-w-0 space-y-4"
            onSubmit={(e) => {
              e.preventDefault();
              void generate();
            }}
          >
            <MachineFields
              value={settings}
              onChange={setSettings}
              disabled={submitting}
            />
            <div className="space-y-1.5">
              <label htmlFor="runtime-endpoint" className="text-sm font-medium">
                {t('runtimeMachines.url')}
              </label>
              <Input
                id="runtime-endpoint"
                type="url"
                dir="ltr"
                autoComplete="off"
                spellCheck={false}
                required
                value={url}
                disabled={submitting}
                onChange={(e) => setUrl(e.target.value)}
                aria-invalid={!endpoint}
                aria-describedby="runtime-url-hint"
              />
              <p
                id="runtime-url-hint"
                className={
                  'text-xs ' +
                  (endpoint ? 'text-muted-foreground' : 'text-destructive')
                }
              >
                {t('runtimeMachines.urlHint')}
              </p>
            </div>
            {error && (
              <p role="alert" className="text-sm text-destructive">
                {t('runtimeMachines.pairFailed')}
              </p>
            )}
            {expired && (
              <p role="status" className="text-sm text-muted-foreground">
                {t('runtimeMachines.expired')}
              </p>
            )}
            <DialogFooter>
              <Button variant="outline" type="button" onClick={onClose}>
                {t('common.cancel')}
              </Button>
              <Button
                type="submit"
                disabled={!endpoint || !validName(settings.name) || submitting}
              >
                {t('runtimeMachines.generate')}
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
