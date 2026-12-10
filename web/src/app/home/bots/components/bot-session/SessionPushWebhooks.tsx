import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Copy,
  Eye,
  EyeOff,
  Pencil,
  Plus,
  RefreshCw,
  Send,
  Trash2,
  Webhook,
} from 'lucide-react';
import { toast } from 'sonner';
import { httpClient } from '@/app/infra/http/HttpClient';
import type { SessionPushWebhook } from '@/app/infra/entities/session';
import { sessionTarget } from '@/app/home/schedules/helpers';
import { copyToClipboard } from '@/app/utils/clipboard';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { cn } from '@/lib/utils';

type Hook = SessionPushWebhook;

function errorMessage(cause: unknown, fallback: string): string {
  return (cause as { msg?: string })?.msg || fallback;
}

function serverTime(value: string | null): string {
  if (!value) return '—';
  const hasZone = value.endsWith('Z') || /[+-]\d{2}:?\d{2}$/.test(value);
  const date = new Date(hasZone ? value : value + 'Z');
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function parseKeywords(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[,，\n]/)
        .map((word) => word.trim())
        .filter(Boolean),
    ),
  );
}

function CopyButton({ value, label }: { value: string; label: string }) {
  const { t } = useTranslation();
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className="size-7 shrink-0"
      title={label}
      aria-label={label}
      onClick={() =>
        copyToClipboard(value).then((ok) =>
          ok
            ? toast.success(t('common.copySuccess'))
            : toast.error(t('common.copyFailed')),
        )
      }
    >
      <Copy className="size-3.5" />
    </Button>
  );
}

interface FormValue {
  name: string;
  secretEnabled: boolean;
  keywords: string;
}

function HookForm({
  initial,
  submitLabel,
  busy,
  onSubmit,
  onCancel,
}: {
  initial: FormValue;
  submitLabel: string;
  busy: boolean;
  onSubmit: (value: FormValue) => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  const [value, setValue] = useState(initial);
  return (
    <form
      className="space-y-3 rounded-md border bg-muted/30 p-3"
      onSubmit={(event) => {
        event.preventDefault();
        if (value.name.trim()) onSubmit(value);
      }}
    >
      <div className="space-y-1.5">
        <Label htmlFor="push-hook-name">{t('sessionPush.name')}</Label>
        <Input
          id="push-hook-name"
          value={value.name}
          maxLength={255}
          placeholder={t('sessionPush.namePlaceholder')}
          onChange={(event) => setValue({ ...value, name: event.target.value })}
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="push-hook-keywords">
          {t('sessionPush.keywordsOptional')}
        </Label>
        <Input
          id="push-hook-keywords"
          value={value.keywords}
          placeholder={t('sessionPush.keywordsPlaceholder')}
          onChange={(event) =>
            setValue({ ...value, keywords: event.target.value })
          }
        />
        <p className="text-xs text-muted-foreground">
          {t('sessionPush.keywordsHint')}
        </p>
      </div>
      <div className="flex items-start justify-between gap-3">
        <div className="space-y-0.5">
          <Label htmlFor="push-hook-sign">{t('sessionPush.signing')}</Label>
          <p className="text-xs text-muted-foreground">
            {t('sessionPush.signingHint')}
          </p>
        </div>
        <Switch
          id="push-hook-sign"
          checked={value.secretEnabled}
          onCheckedChange={(checked) =>
            setValue({ ...value, secretEnabled: checked })
          }
        />
      </div>
      <div className="flex justify-end gap-2">
        <Button type="button" variant="ghost" size="sm" onClick={onCancel}>
          {t('common.cancel')}
        </Button>
        <Button type="submit" size="sm" disabled={busy || !value.name.trim()}>
          {submitLabel}
        </Button>
      </div>
    </form>
  );
}

function HookCard({
  hook,
  canManage,
  busy,
  onToggle,
  onEdit,
  onTest,
  onRotate,
  onDelete,
}: {
  hook: Hook;
  canManage: boolean;
  busy: boolean;
  onToggle: (enabled: boolean) => void;
  onEdit: () => void;
  onTest: () => void;
  onRotate: () => void;
  onDelete: () => void;
}) {
  const { t } = useTranslation();
  const [showSecret, setShowSecret] = useState(false);
  return (
    <li
      className={cn(
        'space-y-2 rounded-md border p-3',
        !hook.enabled && 'bg-muted/40',
      )}
      data-testid="session-push-hook"
    >
      <div className="flex items-center gap-2">
        <span className="min-w-0 flex-1 truncate text-sm font-medium">
          {hook.name}
        </span>
        {canManage ? (
          <Switch
            checked={hook.enabled}
            disabled={busy}
            aria-label={t('sessionPush.enabled')}
            title={t(
              hook.enabled ? 'sessionPush.enabled' : 'sessionPush.disabled',
            )}
            onCheckedChange={onToggle}
          />
        ) : (
          <span className="rounded-full border px-2 py-0.5 text-[11px] text-muted-foreground">
            {t(hook.enabled ? 'sessionPush.enabled' : 'sessionPush.disabled')}
          </span>
        )}
      </div>

      {hook.url ? (
        <div className="flex items-center gap-1 rounded bg-muted px-2 py-1">
          <code className="min-w-0 flex-1 break-all font-mono text-xs">
            {hook.url}
          </code>
          <CopyButton value={hook.url} label={t('sessionPush.copyUrl')} />
        </div>
      ) : (
        <p className="text-xs text-muted-foreground">
          {t('sessionPush.credentialsHidden')}
        </p>
      )}

      <dl className="grid grid-cols-[max-content_1fr] items-center gap-x-3 gap-y-1 text-xs">
        <dt className="text-muted-foreground">{t('sessionPush.signing')}</dt>
        <dd className="flex min-w-0 items-center gap-1">
          {hook.secret ? (
            <>
              <code className="min-w-0 truncate font-mono">
                {showSecret ? hook.secret : '••••••••••••'}
              </code>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-6"
                aria-label={t(
                  showSecret
                    ? 'sessionPush.hideSecret'
                    : 'sessionPush.showSecret',
                )}
                onClick={() => setShowSecret(!showSecret)}
              >
                {showSecret ? (
                  <EyeOff className="size-3.5" />
                ) : (
                  <Eye className="size-3.5" />
                )}
              </Button>
              <CopyButton
                value={hook.secret}
                label={t('sessionPush.copySecret')}
              />
            </>
          ) : hook.credentials_visible ? (
            <span className="text-muted-foreground">
              {t('sessionPush.signingOff')}
            </span>
          ) : (
            <span className="text-muted-foreground">—</span>
          )}
        </dd>
        <dt className="text-muted-foreground">{t('sessionPush.keywords')}</dt>
        <dd className="flex min-w-0 flex-wrap gap-1">
          {hook.keywords.length ? (
            hook.keywords.map((word) => (
              <span
                key={word}
                className="rounded border px-1.5 py-0.5 text-[11px]"
              >
                {word}
              </span>
            ))
          ) : (
            <span className="text-muted-foreground">
              {t('sessionPush.noKeywords')}
            </span>
          )}
        </dd>
        <dt className="text-muted-foreground">{t('sessionPush.lastUsed')}</dt>
        <dd>{serverTime(hook.last_used_at)}</dd>
        {hook.last_error && (
          <>
            <dt className="text-muted-foreground">
              {t('sessionPush.lastError')}
            </dt>
            <dd className="break-all text-destructive">{hook.last_error}</dd>
          </>
        )}
      </dl>

      {canManage && (
        <div className="flex flex-wrap justify-end gap-1">
          <Button
            variant="ghost"
            size="sm"
            className="h-7 gap-1.5"
            disabled={busy || !hook.enabled}
            onClick={onTest}
          >
            <Send className="size-3.5" />
            {t('sessionPush.test')}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 gap-1.5"
            disabled={busy}
            onClick={onEdit}
          >
            <Pencil className="size-3.5" />
            {t('common.edit')}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 gap-1.5"
            disabled={busy}
            onClick={onRotate}
          >
            <RefreshCw className="size-3.5" />
            {t('sessionPush.rotate')}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 gap-1.5 text-destructive hover:text-destructive"
            disabled={busy}
            onClick={onDelete}
          >
            <Trash2 className="size-3.5" />
            {t('common.delete')}
          </Button>
        </div>
      )}
    </li>
  );
}

/**
 * Feishu-compatible push links for one conversation: a header button plus
 * the dialog that lists, creates, tests, rotates and deletes them.
 */
export default function SessionPushWebhooks({
  botId,
  sessionId,
  canManage,
}: {
  botId: string;
  sessionId: string;
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const target = sessionTarget(sessionId);
  const isGroupMember = sessionId.startsWith('groupmember_');
  const [hooks, setHooks] = useState<Hook[]>([]);
  const [open, setOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [rotateTarget, setRotateTarget] = useState<Hook | null>(null);
  const [resetSecret, setResetSecret] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Hook | null>(null);

  const load = useCallback(async () => {
    if (!target) return;
    try {
      const { items } = await httpClient.getSessionPushWebhooks(
        botId,
        sessionId,
      );
      setHooks(items);
    } catch {
      // The entry is optional; failures surface when the dialog acts.
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [botId, sessionId]);

  useEffect(() => {
    setHooks([]);
    load();
  }, [load]);

  if (!target || (!canManage && !hooks.length)) return null;

  const replace = (hook: Hook) =>
    setHooks((current) =>
      current.map((item) => (item.uuid === hook.uuid ? hook : item)),
    );

  async function run<T>(
    id: string,
    action: () => Promise<T>,
    fallback: string,
  ): Promise<T | undefined> {
    setBusy(id);
    try {
      return await action();
    } catch (cause) {
      toast.error(errorMessage(cause, fallback));
      return undefined;
    } finally {
      setBusy(null);
    }
  }

  async function create(value: FormValue) {
    const hook = await run(
      'create',
      () =>
        httpClient.createSessionPushWebhook(botId, {
          name: value.name.trim(),
          session_id: sessionId,
          target_type: target!.target_type,
          target_id: target!.target_id,
          secret_enabled: value.secretEnabled,
          keywords: parseKeywords(value.keywords),
        }),
      t('sessionPush.saveFailed'),
    );
    if (!hook) return;
    setHooks((current) => [...current, hook]);
    setCreating(false);
    toast.success(t('sessionPush.created'));
  }

  async function save(hook: Hook, value: FormValue) {
    const updated = await run(
      hook.uuid,
      () =>
        httpClient.updateSessionPushWebhook(botId, hook.uuid, {
          name: value.name.trim(),
          secret_enabled: value.secretEnabled,
          keywords: parseKeywords(value.keywords),
        }),
      t('sessionPush.saveFailed'),
    );
    if (!updated) return;
    replace(updated);
    setEditing(null);
    toast.success(t('sessionPush.saved'));
  }

  async function toggle(hook: Hook, enabled: boolean) {
    const updated = await run(
      hook.uuid,
      () => httpClient.updateSessionPushWebhook(botId, hook.uuid, { enabled }),
      t('sessionPush.saveFailed'),
    );
    if (updated) replace(updated);
  }

  async function test(hook: Hook) {
    const result = await run(
      hook.uuid,
      () => httpClient.testSessionPushWebhook(botId, hook.uuid),
      t('sessionPush.testFailed'),
    );
    if (!result) return;
    if (result.ok) toast.success(t('sessionPush.testSent'));
    else
      toast.error(
        t('sessionPush.testFailedWith', { error: result.error || '' }),
      );
    load();
  }

  async function rotate() {
    const hook = rotateTarget;
    if (!hook) return;
    setRotateTarget(null);
    const updated = await run(
      hook.uuid,
      () => httpClient.rotateSessionPushWebhook(botId, hook.uuid, resetSecret),
      t('sessionPush.saveFailed'),
    );
    if (!updated) return;
    replace(updated);
    toast.success(t('sessionPush.rotated'));
  }

  async function remove() {
    const hook = deleteTarget;
    if (!hook) return;
    setDeleteTarget(null);
    const done = await run(
      hook.uuid,
      async () => {
        await httpClient.deleteSessionPushWebhook(botId, hook.uuid);
        return true;
      },
      t('sessionPush.deleteFailed'),
    );
    if (!done) return;
    setHooks((current) => current.filter((item) => item.uuid !== hook.uuid));
    toast.success(t('sessionPush.deleted'));
  }

  const example = hooks.find((hook) => hook.url)?.url;

  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="h-7 shrink-0 gap-1.5"
        onClick={() => {
          setOpen(true);
          load();
        }}
      >
        <Webhook className="size-3.5" />
        {hooks.length
          ? t('sessionPush.buttonWithCount', { count: hooks.length })
          : t('sessionPush.button')}
      </Button>

      <Dialog
        open={open}
        onOpenChange={(next) => {
          setOpen(next);
          if (!next) {
            setCreating(false);
            setEditing(null);
          }
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>{t('sessionPush.title')}</DialogTitle>
            <DialogDescription>
              {t('sessionPush.description')}
            </DialogDescription>
          </DialogHeader>

          {isGroupMember && (
            <p className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs">
              {t('sessionPush.groupMemberHint', { groupId: target.target_id })}
            </p>
          )}

          {canManage && !creating && (
            <Button
              variant="outline"
              size="sm"
              className="w-fit gap-1.5"
              onClick={() => {
                setEditing(null);
                setCreating(true);
              }}
            >
              <Plus className="size-3.5" />
              {t('sessionPush.create')}
            </Button>
          )}
          {creating && (
            <HookForm
              initial={{
                name: t('sessionPush.defaultName'),
                secretEnabled: false,
                keywords: '',
              }}
              submitLabel={t('sessionPush.createSubmit')}
              busy={busy === 'create'}
              onSubmit={create}
              onCancel={() => setCreating(false)}
            />
          )}

          {hooks.length ? (
            <ul className="space-y-2">
              {hooks.map((hook) =>
                editing === hook.uuid ? (
                  <li key={hook.uuid}>
                    <HookForm
                      initial={{
                        name: hook.name,
                        secretEnabled: Boolean(hook.secret),
                        keywords: hook.keywords.join(', '),
                      }}
                      submitLabel={t('common.save')}
                      busy={busy === hook.uuid}
                      onSubmit={(value) => save(hook, value)}
                      onCancel={() => setEditing(null)}
                    />
                  </li>
                ) : (
                  <HookCard
                    key={hook.uuid}
                    hook={hook}
                    canManage={canManage}
                    busy={busy === hook.uuid}
                    onToggle={(enabled) => toggle(hook, enabled)}
                    onEdit={() => {
                      setCreating(false);
                      setEditing(hook.uuid);
                    }}
                    onTest={() => test(hook)}
                    onRotate={() => {
                      setResetSecret(false);
                      setRotateTarget(hook);
                    }}
                    onDelete={() => setDeleteTarget(hook)}
                  />
                ),
              )}
            </ul>
          ) : (
            !creating && (
              <p className="py-4 text-center text-sm text-muted-foreground">
                {t('sessionPush.empty')}
              </p>
            )
          )}

          {example && (
            <details className="text-xs">
              <summary className="cursor-pointer text-muted-foreground">
                {t('sessionPush.usage')}
              </summary>
              <p className="mt-2 text-muted-foreground">
                {t('sessionPush.usageHint')}
              </p>
              <pre className="mt-2 overflow-x-auto rounded bg-muted p-2 font-mono text-[11px] leading-relaxed">
                {`curl -X POST '${example}' \\
  -H 'Content-Type: application/json' \\
  -d '{"msg_type":"text","content":{"text":"Build passed"}}'`}
              </pre>
            </details>
          )}
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={Boolean(rotateTarget)}
        onOpenChange={(next) => !next && setRotateTarget(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('sessionPush.rotateTitle')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('sessionPush.rotateDescription')}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {rotateTarget?.secret && (
            <label className="flex items-center gap-2 text-sm">
              <Checkbox
                checked={resetSecret}
                onCheckedChange={(checked) => setResetSecret(checked === true)}
              />
              {t('sessionPush.resetSecret')}
            </label>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction onClick={rotate}>
              {t('sessionPush.rotate')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(next) => !next && setDeleteTarget(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('sessionPush.deleteTitle')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('sessionPush.deleteDescription', {
                name: deleteTarget?.name ?? '',
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-white hover:bg-destructive/90"
              onClick={remove}
            >
              {t('common.delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
