import { useCallback, useEffect, useState } from 'react';
import { ChevronRight, Loader2, RefreshCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group';
import type {
  E2BConfigInput,
  WorkspaceLimits,
  WorkspaceSandboxSettings,
} from '@/app/infra/entities/workspace';
import { backendClient } from '@/app/infra/http';
import {
  PanelBody,
  SettingsGroup,
} from '@/app/home/components/settings-dialog/panel-layout';
import { cn } from '@/lib/utils';
import { useWorkspaceInfo } from './WorkspaceSettingsPanel';

const LIMIT_FIELDS = [
  'timeout_sec',
  'idle_ttl_sec',
  'max_sessions',
  'cpus',
  'memory_mb',
  'pids_limit',
  'workspace_quota_mb',
] as const;

const SANDBOX_LABELS: Record<string, string> = {
  docker: 'Docker',
  e2b: 'E2B',
  nsjail: 'nsjail',
};

/** Where tools and code of this Workspace run, and how much they may use. */
export default function WorkspaceSandboxPanel({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const { permissions } = useWorkspaceInfo(active);
  const canUpdate = permissions.has('workspace.update');
  const [sandbox, setSandbox] = useState<WorkspaceSandboxSettings | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [checking, setChecking] = useState(false);
  const [draftBackend, setDraftBackend] = useState('');
  const [detectedBackends, setDetectedBackends] = useState<
    WorkspaceSandboxSettings['backends']
  >([]);
  const [e2bDraft, setE2bDraft] = useState<E2BConfigInput>({
    api_url: '',
    sandbox_url: '',
    api_key: '',
    template: 'base',
  });
  const [limitDraft, setLimitDraft] = useState<Record<string, string>>({});
  const [e2bReady, setE2bReady] = useState(false);
  const [limitsOpen, setLimitsOpen] = useState(false);

  const resetDraft = useCallback((settings: WorkspaceSandboxSettings) => {
    setLimitDraft(
      Object.fromEntries(
        LIMIT_FIELDS.map((key) => [
          key,
          settings.limits?.[key]?.toString() || '',
        ]),
      ),
    );
    setDraftBackend(settings.effective_backend || '');
    setDetectedBackends(settings.backends);
    setE2bDraft({
      api_url: settings.e2b?.api_url || '',
      sandbox_url: settings.e2b?.sandbox_url || '',
      template: settings.e2b?.template || 'base',
      api_key: '',
    });
    setE2bReady(
      settings.backends.some(
        (item) =>
          item.name === 'e2b' && item.available && item.template_validated,
      ),
    );
  }, []);

  useEffect(() => {
    if (!active) return;
    let current = true;
    setLoading(true);
    backendClient
      .getWorkspaceSandbox()
      .then((settings) => {
        if (!current) return;
        setSandbox(settings);
        resetDraft(settings);
        if (LIMIT_FIELDS.some((key) => settings.limits?.[key] !== undefined))
          setLimitsOpen(true);
      })
      .catch(() => current && toast.error(t('workspaceSandbox.loadFailed')))
      .finally(() => current && setLoading(false));
    return () => {
      current = false;
    };
  }, [active, resetDraft, t]);

  const busy = loading || saving || checking;
  const locked = busy || !canUpdate;
  const selectedEnvironment = detectedBackends.find(
    (item) => item.name === draftBackend,
  );
  const limitSupported = (key: keyof WorkspaceLimits) =>
    Boolean(selectedEnvironment?.limit_capabilities?.[key]);
  const invalidLimits = LIMIT_FIELDS.some((key) => {
    const text = limitDraft[key] || '';
    if (!limitSupported(key) || !text) return false;
    const value = Number(text);
    return (
      !Number.isFinite(value) ||
      value < (key === 'cpus' ? 0.1 : key === 'memory_mb' ? 32 : 1) ||
      (key !== 'cpus' && !Number.isInteger(value)) ||
      value > (sandbox?.limit_caps?.[key] ?? 0)
    );
  });
  const limitsSet = LIMIT_FIELDS.filter((key) => limitDraft[key]).length;
  const dirty =
    LIMIT_FIELDS.some(
      (key) =>
        (limitDraft[key] || '') !== (sandbox?.limits?.[key]?.toString() || ''),
    ) ||
    draftBackend !== (sandbox?.effective_backend || '') ||
    (draftBackend === 'e2b' &&
      (e2bDraft.api_url !== (sandbox?.e2b?.api_url || '') ||
        e2bDraft.sandbox_url !== (sandbox?.e2b?.sandbox_url || '') ||
        e2bDraft.template !== (sandbox?.e2b?.template || 'base') ||
        Boolean(e2bDraft.api_key)));
  const e2bLocked = locked || sandbox?.e2b_configurable === false;

  function editE2b(field: keyof E2BConfigInput, value: string) {
    setE2bDraft((current) => ({ ...current, [field]: value }));
    setE2bReady(false);
    setDetectedBackends((current) =>
      current.map((item) =>
        item.name === 'e2b'
          ? { ...item, available: false, reason: 'not_checked' }
          : item,
      ),
    );
  }

  async function refresh(testRun = false) {
    setChecking(true);
    try {
      const result =
        draftBackend === 'e2b'
          ? await (testRun
              ? backendClient.testWorkspaceSandbox(e2bDraft)
              : backendClient.checkWorkspaceSandbox(e2bDraft))
          : await backendClient.getWorkspaceSandbox(true);
      setDetectedBackends(result.backends);
      setE2bReady(
        result.backends.some(
          (item) =>
            item.name === 'e2b' && item.available && item.template_validated,
        ),
      );
    } catch {
      setE2bReady(false);
      toast.error(t('workspaceSandbox.loadFailed'));
    } finally {
      setChecking(false);
    }
  }

  async function save() {
    setSaving(true);
    try {
      // This preflight only performs read-only checks; saving never creates a sandbox.
      const checked =
        draftBackend === 'e2b'
          ? await backendClient.checkWorkspaceSandbox(e2bDraft)
          : await backendClient.getWorkspaceSandbox(true);
      setDetectedBackends(checked.backends);
      if (
        !checked.backends.some(
          (item) => item.name === draftBackend && item.available,
        )
      ) {
        toast.error(t('workspaceSandbox.saveFailed'));
        return;
      }
      const values: WorkspaceLimits = {};
      const capabilities = checked.backends.find(
        (item) => item.name === draftBackend,
      )?.limit_capabilities;
      for (const key of LIMIT_FIELDS) {
        if (capabilities?.[key] && limitDraft[key])
          values[key] = Number(limitDraft[key]);
      }
      const result = await backendClient.setWorkspaceSandbox(
        draftBackend,
        draftBackend === 'e2b' ? e2bDraft : undefined,
        values,
      );
      setSandbox(result);
      resetDraft(result);
      toast.success(t('workspaceSandbox.saved'));
    } catch {
      toast.error(t('workspaceSandbox.saveFailed'));
    } finally {
      setSaving(false);
    }
  }

  if (!sandbox) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );
  }

  const reason = (name: string | null | undefined) =>
    t(`workspaceSandbox.reasons.${name || 'environment_unavailable'}`);
  const e2bConfigurable = sandbox.e2b_configurable !== false;

  return (
    <>
      <PanelBody className="space-y-6">
        <SettingsGroup
          description={
            <span id="workspace-sandbox-description">
              {t('workspaceSandbox.description')}
            </span>
          }
          actions={
            <Button
              variant="outline"
              size="sm"
              onClick={() => refresh()}
              disabled={busy}
            >
              {checking ? (
                <Loader2 className="size-3.5 animate-spin" />
              ) : (
                <RefreshCw className="size-3.5" />
              )}
              {t('workspaceSandbox.refresh')}
            </Button>
          }
        >
          {detectedBackends.length === 0 ? (
            <p className="px-4 py-3.5 text-sm text-muted-foreground">
              {t('workspaceSandbox.noEnvironment')}
            </p>
          ) : (
            <RadioGroup
              value={draftBackend}
              onValueChange={setDraftBackend}
              disabled={locked}
              aria-label={t('workspaceSandbox.label')}
              aria-describedby="workspace-sandbox-description"
              className="gap-0 divide-y"
            >
              {detectedBackends.map((item) => {
                const label = SANDBOX_LABELS[item.name] || item.name;
                const inUse = sandbox.effective_backend === item.name;
                const canConfigure =
                  item.name === 'e2b' &&
                  !item.available &&
                  e2bConfigurable &&
                  draftBackend !== 'e2b';
                return (
                  <div
                    key={item.name}
                    className={cn(
                      'flex items-center gap-3 px-4 py-3',
                      draftBackend === item.name && 'bg-muted/40',
                    )}
                  >
                    <RadioGroupItem
                      id={`sandbox-backend-${item.name}`}
                      value={item.name}
                      disabled={!item.available}
                      aria-label={label}
                    />
                    <Label
                      htmlFor={`sandbox-backend-${item.name}`}
                      className={cn(
                        'min-w-0 flex-1 flex-col items-start gap-0.5 font-normal',
                        item.available
                          ? 'cursor-pointer'
                          : 'cursor-not-allowed',
                      )}
                    >
                      <span className="flex items-center gap-2 text-sm font-medium">
                        {label}
                        {inUse && (
                          <Badge
                            variant="secondary"
                            className="text-[11px] font-normal"
                          >
                            {t('workspaceSandbox.inUse')}
                          </Badge>
                        )}
                      </span>
                      <span
                        role="status"
                        className={cn(
                          'flex items-center gap-1.5 text-xs',
                          item.available
                            ? 'text-emerald-700 dark:text-emerald-400'
                            : 'text-muted-foreground',
                        )}
                      >
                        <span
                          aria-hidden="true"
                          className={cn(
                            'size-1.5 rounded-full',
                            item.available
                              ? 'bg-emerald-500'
                              : 'bg-muted-foreground/40',
                          )}
                        />
                        {item.available
                          ? t('workspaceSandbox.available')
                          : reason(item.reason)}
                      </span>
                    </Label>
                    {canConfigure && (
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => setDraftBackend('e2b')}
                        disabled={locked}
                      >
                        {t('workspaceSandbox.configureE2b')}
                      </Button>
                    )}
                  </div>
                );
              })}
            </RadioGroup>
          )}
        </SettingsGroup>
        {selectedEnvironment?.managed_processes === false && (
          <p role="status" className="-mt-4 px-1 text-xs text-muted-foreground">
            {t('workspaceSandbox.noManagedProcesses')}
          </p>
        )}
        {sandbox.backend &&
          !detectedBackends.some(
            (item) => item.name === sandbox.backend && item.available,
          ) && (
            <p role="status" className="-mt-4 px-1 text-xs text-destructive">
              {t('workspaceSandbox.unavailable')}
            </p>
          )}

        {draftBackend === 'e2b' && (
          <SettingsGroup
            title={t('workspaceSandbox.e2bTitle')}
            description={t('workspaceSandbox.keyHelp')}
          >
            <div className="space-y-4 p-4">
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="e2b-api-url">
                    {t('workspaceSandbox.apiUrl')}
                  </Label>
                  <Input
                    id="e2b-api-url"
                    type="url"
                    value={e2bDraft.api_url}
                    placeholder="https://api.example.com"
                    onChange={(event) => editE2b('api_url', event.target.value)}
                    disabled={e2bLocked}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="e2b-sandbox-url">
                    {t('workspaceSandbox.sandboxUrl')}
                  </Label>
                  <Input
                    id="e2b-sandbox-url"
                    type="url"
                    value={e2bDraft.sandbox_url}
                    placeholder="https://sandbox.example.com"
                    onChange={(event) =>
                      editE2b('sandbox_url', event.target.value)
                    }
                    disabled={e2bLocked}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="e2b-api-key">API Key</Label>
                  <Input
                    id="e2b-api-key"
                    type="password"
                    autoComplete="new-password"
                    value={e2bDraft.api_key || ''}
                    placeholder={t(
                      sandbox.e2b?.api_key_configured
                        ? 'workspaceSandbox.keyConfigured'
                        : 'workspaceSandbox.keyRequired',
                    )}
                    onChange={(event) => editE2b('api_key', event.target.value)}
                    disabled={e2bLocked}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="e2b-template">
                    {t('workspaceSandbox.template')}
                  </Label>
                  <Input
                    id="e2b-template"
                    value={e2bDraft.template}
                    placeholder="base"
                    onChange={(event) =>
                      editE2b('template', event.target.value)
                    }
                    disabled={e2bLocked}
                  />
                </div>
              </div>
              <div className="flex flex-col gap-2 rounded-md bg-muted/50 p-3 sm:flex-row sm:items-center">
                <div className="min-w-0 flex-1 space-y-0.5 text-xs">
                  {e2bReady ? (
                    <p className="text-emerald-700 dark:text-emerald-400">
                      {t('workspaceSandbox.templateVerified')}
                    </p>
                  ) : (
                    <p role="status" className="text-muted-foreground">
                      {t('workspaceSandbox.checkHint')}
                    </p>
                  )}
                  {selectedEnvironment?.template_validation ===
                    'unsupported' && (
                    <p role="status" className="text-muted-foreground">
                      {t('workspaceSandbox.queryUnsupported')}
                    </p>
                  )}
                  <p className="text-muted-foreground">
                    {t('workspaceSandbox.testRunCost')}
                  </p>
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  className="shrink-0"
                  onClick={() => refresh(true)}
                  disabled={locked}
                >
                  {t('workspaceSandbox.testRun')}
                </Button>
              </div>
            </div>
          </SettingsGroup>
        )}

        <Collapsible open={limitsOpen} onOpenChange={setLimitsOpen}>
          <SettingsGroup>
            <CollapsibleTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                className="group h-auto w-full justify-start gap-3 rounded-lg px-4 py-3.5 text-left font-normal whitespace-normal hover:bg-transparent dark:hover:bg-transparent"
              >
                <span className="min-w-0 flex-1 space-y-0.5">
                  <span className="block text-sm font-medium">
                    {t('workspaceSandbox.limitsTitle')}
                  </span>
                  <span className="block text-xs text-muted-foreground">
                    {limitsSet
                      ? t('workspaceSandbox.limitsSet', { count: limitsSet })
                      : t('workspaceSandbox.limitsDefault')}
                  </span>
                </span>
                <ChevronRight className="size-4 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
              </Button>
            </CollapsibleTrigger>
            <CollapsibleContent>
              <div className="space-y-3 border-t p-4">
                <p className="text-xs text-muted-foreground">
                  {t('workspaceSandbox.limitsHelp')}{' '}
                  {t('workspaceSandbox.quotaCheck')}
                </p>
                <div className="grid gap-x-4 gap-y-3 sm:grid-cols-2">
                  {LIMIT_FIELDS.map((key) => (
                    <div key={key} className="space-y-1.5">
                      <Label htmlFor={`sandbox-limit-${key}`}>
                        {t(`workspaceSandbox.limitLabels.${key}`)}
                      </Label>
                      <Input
                        id={`sandbox-limit-${key}`}
                        type="number"
                        value={limitDraft[key] || ''}
                        placeholder={t('workspaceSandbox.inherit')}
                        min={
                          key === 'cpus' ? 0.1 : key === 'memory_mb' ? 32 : 1
                        }
                        max={sandbox.limit_caps?.[key]}
                        step={key === 'cpus' ? 0.1 : 1}
                        onChange={(event) =>
                          setLimitDraft((current) => ({
                            ...current,
                            [key]: event.target.value,
                          }))
                        }
                        disabled={!limitSupported(key) || locked}
                      />
                      <p className="text-xs text-muted-foreground">
                        {limitSupported(key)
                          ? t('workspaceSandbox.limitMax', {
                              value: sandbox.limit_caps?.[key],
                            })
                          : t(
                              draftBackend === 'e2b'
                                ? 'workspaceSandbox.e2bLimitUnsupported'
                                : 'workspaceSandbox.limitUnsupported',
                            )}
                      </p>
                    </div>
                  ))}
                </div>
                {invalidLimits && (
                  <p role="alert" className="text-xs text-destructive">
                    {t('workspaceSandbox.invalidLimits')}
                  </p>
                )}
              </div>
            </CollapsibleContent>
          </SettingsGroup>
        </Collapsible>
      </PanelBody>
      <div className="flex shrink-0 items-center justify-end gap-2 border-t px-3 py-3 sm:px-6">
        <p className="mr-auto text-xs text-muted-foreground">
          {dirty
            ? t('workspaceSandbox.unsaved')
            : t('workspaceSandbox.current', {
                backend:
                  SANDBOX_LABELS[sandbox.effective_backend || ''] ||
                  sandbox.effective_backend ||
                  '—',
              })}
        </p>
        {dirty && (
          <Button
            size="sm"
            variant="outline"
            disabled={saving || checking}
            onClick={() => resetDraft(sandbox)}
          >
            {t('workspaceSandbox.cancel')}
          </Button>
        )}
        <Button
          size="sm"
          onClick={save}
          disabled={
            busy ||
            !dirty ||
            !canUpdate ||
            !draftBackend ||
            invalidLimits ||
            (selectedEnvironment?.available === false &&
              selectedEnvironment.reason !== 'not_checked')
          }
        >
          {saving && <Loader2 className="size-3.5 animate-spin" />}
          {t('workspaceSandbox.confirm')}
        </Button>
      </div>
    </>
  );
}
