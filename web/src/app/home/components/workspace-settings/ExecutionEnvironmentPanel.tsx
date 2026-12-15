import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Cloud,
  Container,
  ExternalLink,
  HelpCircle,
  Loader2,
  Play,
  RefreshCw,
  Shield,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';
import type {
  CurrentWorkspace,
  E2BConfigInput,
  E2BSourceMode,
  WorkspaceLimits,
  WorkspaceSandboxSettings,
} from '@/app/infra/entities/workspace';
import { backendClient, systemInfo } from '@/app/infra/http';
import { PanelBody } from '@/app/home/components/settings-dialog/panel-layout';

interface ExecutionEnvironmentPanelProps {
  active: boolean;
}

const PER_SANDBOX_LIMIT_FIELDS = [
  'cpus',
  'memory_mb',
  'pids_limit',
  'workspace_quota_mb',
] as const;

const RUNTIME_POLICY_LIMIT_FIELDS = [
  'timeout_sec',
  'idle_ttl_sec',
  'max_sessions',
] as const;

const LIMIT_FIELDS = [
  ...PER_SANDBOX_LIMIT_FIELDS,
  ...RUNTIME_POLICY_LIMIT_FIELDS,
] as const;

const PROTOCOL_MAX_LIMITS: Partial<Record<keyof WorkspaceLimits, number>> = {
  idle_ttl_sec: 86400,
  max_sessions: 1024,
};

const SANDBOX_LABELS: Record<string, string> = {
  docker: 'Docker',
  e2b: 'E2B',
  nsjail: 'nsjail',
  opensandbox: 'OpenSandbox',
};

const DEFAULT_E2B_API_URL = 'https://api.e2b.app';
const DEFAULT_E2B_SANDBOX_URL = 'https://sandbox.e2b.app';
const CREDITS_PER_DISPLAY_CREDIT = 5000;

function activeSource(
  settings: WorkspaceSandboxSettings | null,
): E2BSourceMode {
  return settings?.e2b?.source !== 'workspace' &&
    settings?.platform_sandbox?.ready
    ? 'platform'
    : 'workspace';
}

function renderBackendIcon(name: string) {
  switch (name) {
    case 'docker':
      return <Container className="size-4 shrink-0" />;
    case 'nsjail':
      return <Shield className="size-4 shrink-0" />;
    case 'e2b':
    case 'opensandbox':
      return <Cloud className="size-4 shrink-0" />;
    default:
      return <Container className="size-4 shrink-0" />;
  }
}

export default function ExecutionEnvironmentPanel({
  active,
}: ExecutionEnvironmentPanelProps) {
  const { t } = useTranslation();
  const [workspaceInfo, setWorkspaceInfo] = useState<CurrentWorkspace | null>(
    null,
  );
  const [sandbox, setSandbox] = useState<WorkspaceSandboxSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [checkFailed, setCheckFailed] = useState(false);
  const [savingSandbox, setSavingSandbox] = useState(false);
  const [checkingSandbox, setCheckingSandbox] = useState(false);
  const [testingE2b, setTestingE2b] = useState(false);
  const [limitsExpanded, setLimitsExpanded] = useState(false);
  const [draftBackend, setDraftBackend] = useState('');
  const [detection, setDetection] = useState<
    Pick<WorkspaceSandboxSettings, 'enabled' | 'backends'>
  >({ enabled: false, backends: [] });
  const detectedBackends = sandbox ? detection.backends : [];
  const [e2bDraft, setE2bDraft] = useState<E2BConfigInput>({
    api_url: DEFAULT_E2B_API_URL,
    sandbox_url: DEFAULT_E2B_SANDBOX_URL,
    api_key: '',
    template: 'base',
  });
  const [limitDraft, setLimitDraft] = useState<Record<string, string>>({});
  const [e2bReady, setE2bReady] = useState(false);
  const [e2bMode, setE2bMode] = useState<E2BSourceMode>('workspace');

  const getBaselineLimitText = useCallback(
    (
      settings: WorkspaceSandboxSettings | null,
      key: keyof WorkspaceLimits,
    ): string => {
      const override = settings?.limits?.[key];
      if (override !== undefined && override !== null) {
        return override.toString();
      }
      const defaultVal = settings?.limit_defaults?.[key];
      if (defaultVal !== undefined && defaultVal !== null) {
        return defaultVal.toString();
      }
      return '';
    },
    [],
  );

  const resetSandboxDraft = useCallback(
    (settings: WorkspaceSandboxSettings) => {
      setLimitDraft(
        Object.fromEntries(
          LIMIT_FIELDS.map((key) => [key, getBaselineLimitText(settings, key)]),
        ),
      );
      setDraftBackend(
        settings.effective_backend || settings.backends[0]?.name || '',
      );
      setDetection(settings);
      setCheckFailed(false);
      setE2bDraft({
        api_url: settings.e2b?.api_url || DEFAULT_E2B_API_URL,
        sandbox_url: settings.e2b?.sandbox_url || DEFAULT_E2B_SANDBOX_URL,
        template: settings.e2b?.template || 'base',
        api_key: '',
      });
      setE2bMode(activeSource(settings));
      setE2bReady(
        settings.backends.some(
          (item) =>
            item.name === 'e2b' && item.available && item.template_validated,
        ),
      );
    },
    [getBaselineLimitText],
  );

  const loadEnvironment = useCallback(
    async (refresh = false) => {
      setLoading(true);
      try {
        const [current, sandboxSettings] = await Promise.all([
          backendClient.getCurrentWorkspace(),
          backendClient.getWorkspaceSandbox(refresh),
        ]);
        setWorkspaceInfo(current);
        setSandbox(sandboxSettings);
        resetSandboxDraft(sandboxSettings);
      } catch {
        setSandbox(null);
        setCheckFailed(true);
      } finally {
        setLoading(false);
      }
    },
    [resetSandboxDraft],
  );

  useEffect(() => {
    if (active) void loadEnvironment();
  }, [active, loadEnvironment]);

  const permissions = useMemo(
    () => new Set(workspaceInfo?.permissions ?? []),
    [workspaceInfo],
  );
  const canUpdate = permissions.has('workspace.update');

  const selectedEnvironment = detectedBackends.find(
    (item) => item.name === draftBackend,
  );
  const limitSupported = (key: keyof WorkspaceLimits) =>
    Boolean(selectedEnvironment?.limit_capabilities?.[key]);

  const getEffectiveMax = (key: keyof WorkspaceLimits): number | undefined => {
    const cap = sandbox?.limit_caps?.[key];
    const protocolMax = PROTOCOL_MAX_LIMITS[key];
    if (cap != null && protocolMax != null) {
      return Math.min(cap, protocolMax);
    }
    return cap ?? protocolMax;
  };

  const invalidLimits = LIMIT_FIELDS.some((key) => {
    const text = limitDraft[key] || '';
    if (!limitSupported(key) || !text) return false;
    const value = Number(text);
    const maxAllowed = getEffectiveMax(key);
    return (
      !Number.isFinite(value) ||
      value < (key === 'cpus' ? 0.1 : key === 'memory_mb' ? 32 : 1) ||
      (key !== 'cpus' && !Number.isInteger(value)) ||
      (maxAllowed !== undefined && value > maxAllowed)
    );
  });

  const limitsDirty = LIMIT_FIELDS.some((key) => {
    if (!limitSupported(key)) return false;
    const current = (limitDraft[key] || '').trim();
    const baseline = getBaselineLimitText(sandbox, key).trim();
    if (current === baseline) return false;
    if (current && baseline && Number(current) === Number(baseline)) {
      return false;
    }
    return true;
  });

  const switchingBackend =
    Boolean(draftBackend) &&
    draftBackend !== (sandbox?.effective_backend || '');

  const platformReady = Boolean(sandbox?.platform_sandbox?.ready);
  const activeE2bMode = activeSource(sandbox);
  const platformSelected = e2bMode === 'platform' && platformReady;
  const targetSource =
    draftBackend === 'e2b' && sandbox?.platform_sandbox ? e2bMode : undefined;
  const checkHint = t(
    platformSelected
      ? 'workspaceSandbox.e2bModes.platformCheckHint'
      : 'workspaceSandbox.checkHint',
  );

  const e2bModeDirty =
    draftBackend === 'e2b' && platformReady && e2bMode !== activeE2bMode;

  const e2bFieldsDirty =
    draftBackend === 'e2b' &&
    (e2bDraft.api_url !== (sandbox?.e2b?.api_url || DEFAULT_E2B_API_URL) ||
      e2bDraft.sandbox_url !==
        (sandbox?.e2b?.sandbox_url || DEFAULT_E2B_SANDBOX_URL) ||
      e2bDraft.template !== (sandbox?.e2b?.template || 'base') ||
      Boolean(e2bDraft.api_key));

  const e2bDirty = e2bMode === 'workspace' && e2bFieldsDirty;
  const e2bPayload =
    draftBackend === 'e2b' &&
    !platformSelected &&
    (e2bFieldsDirty || !sandbox?.e2b?.api_key_configured)
      ? e2bDraft
      : undefined;

  const sandboxDirty =
    limitsDirty || switchingBackend || e2bModeDirty || e2bDirty;

  const e2bMissingKey =
    draftBackend === 'e2b' &&
    e2bMode === 'workspace' &&
    !sandbox?.e2b?.api_key_configured &&
    !e2bDraft.api_key?.trim();
  const e2bConfigurable = sandbox?.e2b_configurable !== false;
  const e2bFailedCheck =
    draftBackend === 'e2b' &&
    e2bMode === 'workspace' &&
    selectedEnvironment?.available === false &&
    selectedEnvironment?.reason !== 'not_checked' &&
    selectedEnvironment?.reason !== 'missing_credentials';
  const backendSaveBlocked =
    draftBackend === 'e2b'
      ? !e2bConfigurable || e2bMissingKey || e2bFailedCheck
      : selectedEnvironment?.available === false;

  const busy = loading || savingSandbox || checkingSandbox || testingE2b;

  const limitSummaryParts = useMemo(() => {
    const parts: string[] = [];
    const readVal = (key: keyof WorkspaceLimits) =>
      (limitDraft[key] || '').trim();
    if (limitSupported('cpus') && readVal('cpus')) {
      parts.push(
        t('workspaceSandbox.limitSummary.cpus', { value: readVal('cpus') }),
      );
    }
    if (limitSupported('memory_mb') && readVal('memory_mb')) {
      parts.push(
        t('workspaceSandbox.limitSummary.memory', {
          value: readVal('memory_mb'),
        }),
      );
    }
    if (limitSupported('workspace_quota_mb') && readVal('workspace_quota_mb')) {
      parts.push(
        t('workspaceSandbox.limitSummary.quota', {
          value: readVal('workspace_quota_mb'),
        }),
      );
    }
    if (limitSupported('timeout_sec') && readVal('timeout_sec')) {
      parts.push(
        t('workspaceSandbox.limitSummary.timeout', {
          value: readVal('timeout_sec'),
        }),
      );
    }
    if (
      !limitSupported('cpus') &&
      limitSupported('idle_ttl_sec') &&
      readVal('idle_ttl_sec')
    ) {
      parts.push(
        t('workspaceSandbox.limitSummary.idle', {
          value: readVal('idle_ttl_sec'),
        }),
      );
    }
    if (limitSupported('max_sessions') && readVal('max_sessions')) {
      parts.push(
        t('workspaceSandbox.limitSummary.sessions', {
          value: readVal('max_sessions'),
        }),
      );
    }
    return parts;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [limitDraft, selectedEnvironment, t]);

  function editE2b(field: keyof E2BConfigInput, value: string) {
    setE2bDraft((current) => ({ ...current, [field]: value }));
    resetE2bCheck();
  }

  function resetE2bCheck() {
    setE2bReady(false);
    setDetection((current) => ({
      ...current,
      backends: current.backends.map((item) =>
        item.name === 'e2b'
          ? {
              ...item,
              available: false,
              template_validated: false,
              template_validation: undefined,
              reason: 'not_checked',
            }
          : item,
      ),
    }));
  }

  async function refreshSandbox(testRun = false) {
    if (testRun) {
      setTestingE2b(true);
    } else {
      setCheckingSandbox(true);
    }
    try {
      const result =
        testRun && draftBackend === 'opensandbox'
          ? await backendClient.testWorkspaceSandbox(
              undefined,
              undefined,
              draftBackend,
            )
          : testRun && !platformSelected
            ? await backendClient.testWorkspaceSandbox(e2bDraft, targetSource)
            : draftBackend === 'e2b' && (testRun || sandboxDirty)
              ? await backendClient.checkWorkspaceSandbox(
                  e2bPayload,
                  targetSource,
                )
              : await backendClient.getWorkspaceSandbox(true);
      if (!testRun && !sandboxDirty) {
        setSandbox(result);
        resetSandboxDraft(result);
        return;
      }
      setDetection(result);
      setCheckFailed(false);
      setE2bReady(
        result.backends.some(
          (item) =>
            item.name === 'e2b' &&
            item.available &&
            ((testRun && platformSelected) || item.template_validated),
        ),
      );
    } catch {
      setE2bReady(false);
      setCheckFailed(true);
    } finally {
      setCheckingSandbox(false);
      setTestingE2b(false);
    }
  }

  async function saveSandbox() {
    setSavingSandbox(true);
    try {
      // Preflight performs read-only checks only; saving never creates a sandbox.
      const checked =
        draftBackend === 'e2b'
          ? await backendClient.checkWorkspaceSandbox(e2bPayload, targetSource)
          : await backendClient.getWorkspaceSandbox(true);
      setDetection(checked);
      setCheckFailed(false);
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
        if (!capabilities?.[key]) continue;
        const text = (limitDraft[key] || '').trim();
        if (!text) continue;
        const numeric = Number(text);
        const defaultVal = sandbox?.limit_defaults?.[key];
        // Keep untouched deployment defaults inherited rather than pinning them.
        if (
          defaultVal !== undefined &&
          defaultVal !== null &&
          numeric === defaultVal
        ) {
          continue;
        }
        values[key] = numeric;
      }
      const result = await backendClient.setWorkspaceSandbox(
        draftBackend,
        e2bPayload,
        values,
        targetSource,
      );
      setSandbox(result);
      resetSandboxDraft(result);
      toast.success(t('workspaceSandbox.saved'));
    } catch {
      toast.error(t('workspaceSandbox.saveFailed'));
    } finally {
      setSavingSandbox(false);
    }
  }

  if (loading && !sandbox) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );
  }

  const selfHosted =
    systemInfo.deployment_mode !== 'cloud' &&
    workspaceInfo?.workspace.source === 'local';
  const noBackends = detectedBackends.length === 0;
  const allUnavailable = detectedBackends.every((item) => !item.available);

  const draftBackendLabel = SANDBOX_LABELS[draftBackend] || draftBackend;

  const selectedReasonText =
    selectedEnvironment && !selectedEnvironment.available
      ? t(
          `workspaceSandbox.reasons.${selectedEnvironment.reason || 'environment_unavailable'}`,
        )
      : null;

  const showE2bFeedback =
    e2bReady ||
    (!platformSelected &&
      selectedEnvironment?.template_validation === 'unsupported') ||
    (!e2bReady &&
      selectedReasonText &&
      selectedEnvironment?.reason !== 'missing_credentials' &&
      selectedEnvironment?.reason !== 'not_checked');

  function renderLimitField(key: keyof WorkspaceLimits) {
    const supported = limitSupported(key);
    const cap = sandbox?.limit_caps?.[key];
    const isNsjailCgroupField =
      draftBackend === 'nsjail' &&
      (key === 'cpus' || key === 'memory_mb' || key === 'pids_limit');
    const fieldHint = t(`workspaceSandbox.limitHints.${key}`);
    const unsupportedHint = !supported
      ? t(
          draftBackend === 'e2b'
            ? 'workspaceSandbox.e2bLimitUnsupported'
            : isNsjailCgroupField
              ? 'workspaceSandbox.nsjailCgroupUnsupported'
              : 'workspaceSandbox.limitUnsupported',
        )
      : null;

    return (
      <div key={key} className={cn('space-y-1.5', !supported && 'opacity-55')}>
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1">
            <Label htmlFor={`sandbox-limit-${key}`} className="text-xs">
              {t(`workspaceSandbox.limitLabels.${key}`)}
            </Label>
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  className="inline-flex text-muted-foreground transition-colors hover:text-foreground"
                  aria-label={
                    unsupportedHint
                      ? `${fieldHint} ${unsupportedHint}`
                      : fieldHint
                  }
                >
                  <HelpCircle className="size-3.5" />
                </button>
              </TooltipTrigger>
              <TooltipContent className="max-w-xs space-y-1">
                <p>{fieldHint}</p>
                {unsupportedHint && (
                  <p className="opacity-85">{unsupportedHint}</p>
                )}
              </TooltipContent>
            </Tooltip>
          </div>
          {supported && cap != null && (
            <span className="text-[11px] text-muted-foreground">
              {t('workspaceSandbox.limitMax', { value: cap })}
            </span>
          )}
        </div>
        <Input
          id={`sandbox-limit-${key}`}
          type="number"
          value={supported ? limitDraft[key] || '' : ''}
          placeholder={
            !supported
              ? '—'
              : sandbox?.limit_defaults?.[key] != null
                ? String(sandbox.limit_defaults[key])
                : t('cloudPlans.unlimited')
          }
          min={key === 'cpus' ? 0.1 : key === 'memory_mb' ? 32 : 1}
          max={getEffectiveMax(key)}
          step={key === 'cpus' ? 0.1 : 1}
          onChange={(event) =>
            setLimitDraft((current) => ({
              ...current,
              [key]: event.target.value,
            }))
          }
          disabled={!supported || busy || !canUpdate}
        />
      </div>
    );
  }

  return (
    <>
      <PanelBody className="space-y-4">
        {!checkFailed &&
          !noBackends &&
          sandbox?.backend &&
          !sandbox.backends.some(
            (item) => item.name === sandbox.backend && item.available,
          ) && (
            <div
              role="status"
              className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2.5 text-xs text-destructive"
            >
              <AlertCircle className="mt-0.5 size-4 shrink-0" />
              <span>{t('workspaceSandbox.unavailable')}</span>
            </div>
          )}

        {/* Environment selector */}
        <section className="space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-xs font-medium text-muted-foreground">
              {t('workspaceSandbox.selectTitle')}
            </h3>
            <Button
              variant="ghost"
              size="sm"
              className="h-7 gap-1.5 px-2 text-xs text-muted-foreground hover:text-foreground"
              onClick={() =>
                sandbox ? refreshSandbox(false) : loadEnvironment(true)
              }
              disabled={busy}
            >
              {checkingSandbox ? (
                <Loader2 className="size-3.5 animate-spin" />
              ) : (
                <RefreshCw className="size-3.5" />
              )}
              {t('workspaceSandbox.refresh')}
            </Button>
          </div>

          {checkFailed ? (
            <div
              role="alert"
              className="flex items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2.5 text-sm text-destructive"
            >
              <AlertCircle className="size-4 shrink-0" />
              {t('workspaceSandbox.loadFailed')}
            </div>
          ) : noBackends ? (
            <div
              role="status"
              className="space-y-1 rounded-lg border bg-muted/30 p-4"
            >
              <p className="text-sm font-medium">
                {detection.enabled
                  ? t('workspaceSandbox.noneDetected')
                  : t('workspaceSandbox.boxDisabled')}
              </p>
              <p className="text-xs text-muted-foreground">
                {!selfHosted
                  ? t('workspaceSandbox.cloudHint')
                  : detection.enabled
                    ? t('workspaceSandbox.runtimeHint')
                    : t('workspaceSandbox.enableHint')}
              </p>
            </div>
          ) : allUnavailable && !sandbox?.backend ? (
            <p role="status" className="text-sm text-muted-foreground">
              {t('workspaceSandbox.noEnvironment')}
            </p>
          ) : null}

          <div
            role="radiogroup"
            aria-label={t('workspaceSandbox.label')}
            className="grid grid-cols-1 gap-2.5 empty:hidden sm:grid-cols-3"
          >
            {detectedBackends.map((item) => {
              const selected = draftBackend === item.name;
              const isEffective = sandbox?.effective_backend === item.name;
              const isConfigurableWarning =
                !item.available &&
                (item.reason === 'missing_credentials' ||
                  item.reason === 'not_checked');
              const statusText = item.available
                ? t('workspaceSandbox.available')
                : t(
                    `workspaceSandbox.reasons.${item.reason || 'environment_unavailable'}`,
                  );
              const descKey = `workspaceSandbox.backendDescriptions.${item.name}`;
              const description = t(descKey, { defaultValue: '' });

              return (
                <button
                  key={item.name}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  disabled={savingSandbox || !canUpdate}
                  onClick={() => setDraftBackend(item.name)}
                  className={cn(
                    'flex flex-col gap-2 rounded-lg border p-3.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                    selected
                      ? 'border-primary bg-primary/[0.04] ring-1 ring-primary/20'
                      : 'border-border bg-card hover:border-foreground/25 hover:bg-muted/40',
                  )}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="flex items-center gap-2 text-sm font-semibold">
                      {renderBackendIcon(item.name)}
                      {SANDBOX_LABELS[item.name] || item.name}
                    </span>
                    {isEffective && (
                      <Badge
                        variant="secondary"
                        className="shrink-0 bg-emerald-500/10 px-1.5 py-0 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                      >
                        {t('workspaceSandbox.activeBadge')}
                      </Badge>
                    )}
                  </div>
                  {description && (
                    <p className="text-xs text-muted-foreground">
                      {description}
                    </p>
                  )}
                  <div className="mt-auto flex flex-wrap items-center gap-x-2 gap-y-1 pt-0.5 text-[11px] text-muted-foreground">
                    <span className="inline-flex min-w-0 items-center gap-1.5">
                      <span
                        className={cn(
                          'size-1.5 shrink-0 rounded-full',
                          item.available
                            ? 'bg-emerald-500'
                            : isConfigurableWarning
                              ? 'bg-amber-500'
                              : 'bg-destructive/70',
                        )}
                      />
                      <span className="truncate" title={statusText}>
                        {statusText}
                      </span>
                    </span>
                    {item.managed_processes === false && (
                      <span className="text-muted-foreground/75">
                        · {t('workspaceSandbox.noStdioMcpShort')}
                      </span>
                    )}
                  </div>
                </button>
              );
            })}
          </div>
        </section>

        {selectedEnvironment?.capabilities?.execution_probe && (
          <section className="flex flex-wrap items-center gap-3 rounded-lg border p-4">
            <Button
              variant="outline"
              size="sm"
              onClick={() => refreshSandbox(true)}
              disabled={
                busy ||
                !canUpdate ||
                (!selectedEnvironment.available && !selectedEnvironment.probe)
              }
            >
              {testingE2b ? (
                <Loader2 className="size-3.5 animate-spin" />
              ) : (
                <Play className="size-3.5" />
              )}
              {t('workspaceSandbox.testConnection')}
            </Button>
            <span className="text-xs text-muted-foreground" role="status">
              {selectedEnvironment.probe
                ? `${t(selectedEnvironment.probe.ok ? 'workspaceSandbox.connectionOk' : 'workspaceSandbox.reasons.probe_failed')} · ${selectedEnvironment.probe.duration_ms} ms`
                : t('workspaceSandbox.testRunCost')}
            </span>
          </section>
        )}

        {/* E2B connection configuration */}
        {selectedEnvironment?.name === 'e2b' && (
          <section className="space-y-4 rounded-lg border p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <h3 className="text-sm font-semibold">
                  {t('workspaceSandbox.configureE2b')}
                </h3>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <button
                      type="button"
                      className="inline-flex text-muted-foreground transition-colors hover:text-foreground"
                      aria-label={checkHint}
                    >
                      <HelpCircle className="size-3.5" />
                    </button>
                  </TooltipTrigger>
                  <TooltipContent className="max-w-xs">
                    {checkHint}
                  </TooltipContent>
                </Tooltip>
                {e2bReady && (
                  <Badge
                    variant="secondary"
                    className="gap-1 bg-emerald-500/10 text-[11px] font-normal text-emerald-700 dark:text-emerald-300"
                  >
                    <CheckCircle2 className="size-3" />
                    {t('workspaceSandbox.connectionOk')}
                  </Badge>
                )}
              </div>
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="inline-flex">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => refreshSandbox(true)}
                      disabled={
                        busy ||
                        !canUpdate ||
                        !e2bConfigurable ||
                        (e2bMode === 'workspace' && e2bMissingKey)
                      }
                    >
                      {testingE2b ? (
                        <Loader2 className="size-3.5 animate-spin" />
                      ) : (
                        <Play className="size-3.5" />
                      )}
                      {t('workspaceSandbox.testConnection')}
                    </Button>
                  </span>
                </TooltipTrigger>
                <TooltipContent className="max-w-xs">
                  {platformSelected
                    ? checkHint
                    : t('workspaceSandbox.testRunCost')}
                </TooltipContent>
              </Tooltip>
            </div>

            {platformReady && sandbox?.platform_sandbox && (
              <div className="space-y-3">
                <div
                  role="radiogroup"
                  aria-label={t('workspaceSandbox.e2bModes.title')}
                  className="grid gap-2.5 sm:grid-cols-2"
                >
                  {(
                    [
                      {
                        mode: 'platform' as const,
                        title:
                          sandbox.platform_sandbox.display_name?.trim() ||
                          t('workspaceSandbox.e2bModes.platformTitle'),
                        desc:
                          sandbox.platform_sandbox.display_description?.trim() ||
                          t('workspaceSandbox.e2bModes.platformDesc'),
                      },
                      {
                        mode: 'workspace' as const,
                        title: t('workspaceSandbox.e2bModes.customTitle'),
                        desc: t('workspaceSandbox.e2bModes.customDesc'),
                      },
                    ] as const
                  ).map((option) => {
                    const isSelected = e2bMode === option.mode;
                    const isCurrentActive = activeE2bMode === option.mode;
                    return (
                      <button
                        key={option.mode}
                        type="button"
                        role="radio"
                        aria-checked={isSelected}
                        disabled={busy || !canUpdate || !e2bConfigurable}
                        onClick={() => {
                          if (!isSelected) {
                            setE2bMode(option.mode);
                            resetE2bCheck();
                          }
                        }}
                        className={cn(
                          'flex flex-col gap-1.5 rounded-lg border p-3 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                          isSelected
                            ? 'border-primary bg-primary/[0.04] ring-1 ring-primary/20'
                            : 'border-border bg-card hover:border-foreground/25 hover:bg-muted/40',
                        )}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-xs font-semibold">
                            {option.title}
                          </span>
                          {isCurrentActive && (
                            <Badge
                              variant="secondary"
                              className="shrink-0 bg-emerald-500/10 px-1.5 py-0 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                            >
                              {t('workspaceSandbox.activeBadge')}
                            </Badge>
                          )}
                        </div>
                        <p className="text-[11px] text-muted-foreground">
                          {option.desc}
                        </p>
                      </button>
                    );
                  })}
                </div>

                {e2bMode === 'platform' && (
                  <div className="space-y-1.5 rounded-md border bg-muted/30 p-3 text-xs">
                    {(() => {
                      const ps = sandbox.platform_sandbox;
                      const memoryMb = Math.max(
                        256,
                        Math.round(ps.default_cpus * ps.memory_mb_per_vcpu),
                      );
                      const gib = memoryMb / 1024;
                      const rate =
                        (ps.default_cpus * ps.credits_per_vcpu_second +
                          gib * ps.credits_per_gib_second) /
                        CREDITS_PER_DISPLAY_CREDIT;
                      const perSec = Number(rate.toPrecision(6));
                      const perHour = (rate * 3600).toFixed(2);
                      const minBalance =
                        ps.min_balance_credits / CREDITS_PER_DISPLAY_CREDIT;
                      const notice = ps.display_notice?.trim() || '';
                      const rulesUrl = ps.billing_rules_url?.trim() || '';
                      const safeRulesUrl =
                        rulesUrl.startsWith('https://') ||
                        rulesUrl.startsWith('http://')
                          ? rulesUrl
                          : '';
                      return (
                        <>
                          <div className="font-medium text-foreground">
                            {t('workspaceSandbox.e2bModes.platformSummary', {
                              cpus: ps.default_cpus,
                              gib: Number(gib.toFixed(3)),
                              perSec,
                              perHour,
                            })}
                          </div>
                          <p className="text-[11px] text-muted-foreground">
                            {t('workspaceSandbox.e2bModes.platformPolicy', {
                              minSeconds: ps.min_charge_seconds,
                              minBalance,
                            })}
                          </p>
                          {notice && (
                            <p className="text-[11px] text-muted-foreground">
                              {notice}
                            </p>
                          )}
                          {safeRulesUrl && (
                            <div>
                              <a
                                href={safeRulesUrl}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="inline-flex items-center gap-1 text-[11px] font-medium text-primary hover:underline"
                              >
                                {t(
                                  'workspaceSandbox.e2bModes.billingRulesLink',
                                )}
                                <ExternalLink className="size-3" />
                              </a>
                            </div>
                          )}
                        </>
                      );
                    })()}
                  </div>
                )}
              </div>
            )}

            {(!platformReady || e2bMode === 'workspace') && (
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <div className="flex items-center gap-1">
                    <Label htmlFor="e2b-api-url" className="text-xs">
                      {t('workspaceSandbox.apiUrl')}
                    </Label>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex text-muted-foreground transition-colors hover:text-foreground"
                          aria-label={t('workspaceSandbox.e2bHints.apiUrl')}
                        >
                          <HelpCircle className="size-3.5" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-xs">
                        {t('workspaceSandbox.e2bHints.apiUrl')}
                      </TooltipContent>
                    </Tooltip>
                  </div>
                  <Input
                    id="e2b-api-url"
                    type="url"
                    value={e2bDraft.api_url}
                    placeholder={DEFAULT_E2B_API_URL}
                    onChange={(event) => editE2b('api_url', event.target.value)}
                    disabled={
                      savingSandbox ||
                      checkingSandbox ||
                      testingE2b ||
                      !canUpdate ||
                      !e2bConfigurable
                    }
                  />
                </div>
                <div className="space-y-1.5">
                  <div className="flex items-center gap-1">
                    <Label htmlFor="e2b-sandbox-url" className="text-xs">
                      {t('workspaceSandbox.sandboxUrl')}
                    </Label>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex text-muted-foreground transition-colors hover:text-foreground"
                          aria-label={t('workspaceSandbox.e2bHints.sandboxUrl')}
                        >
                          <HelpCircle className="size-3.5" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-xs">
                        {t('workspaceSandbox.e2bHints.sandboxUrl')}
                      </TooltipContent>
                    </Tooltip>
                  </div>
                  <Input
                    id="e2b-sandbox-url"
                    type="url"
                    value={e2bDraft.sandbox_url}
                    placeholder={DEFAULT_E2B_SANDBOX_URL}
                    onChange={(event) =>
                      editE2b('sandbox_url', event.target.value)
                    }
                    disabled={
                      savingSandbox ||
                      checkingSandbox ||
                      testingE2b ||
                      !canUpdate ||
                      !e2bConfigurable
                    }
                  />
                </div>
                <div className="space-y-1.5">
                  <div className="flex items-center gap-1">
                    <Label htmlFor="e2b-api-key" className="text-xs">
                      API Key
                    </Label>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex text-muted-foreground transition-colors hover:text-foreground"
                          aria-label={t('workspaceSandbox.e2bHints.apiKey')}
                        >
                          <HelpCircle className="size-3.5" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-xs">
                        {t('workspaceSandbox.e2bHints.apiKey')}
                      </TooltipContent>
                    </Tooltip>
                  </div>
                  <Input
                    id="e2b-api-key"
                    type="password"
                    autoComplete="new-password"
                    value={e2bDraft.api_key || ''}
                    placeholder={t(
                      sandbox?.e2b?.api_key_configured
                        ? 'workspaceSandbox.keyConfigured'
                        : 'workspaceSandbox.keyRequired',
                    )}
                    onChange={(event) => editE2b('api_key', event.target.value)}
                    disabled={
                      savingSandbox ||
                      checkingSandbox ||
                      testingE2b ||
                      !canUpdate ||
                      !e2bConfigurable
                    }
                  />
                </div>
                <div className="space-y-1.5">
                  <div className="flex items-center gap-1">
                    <Label htmlFor="e2b-template" className="text-xs">
                      {t('workspaceSandbox.template')}
                    </Label>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex text-muted-foreground transition-colors hover:text-foreground"
                          aria-label={t('workspaceSandbox.e2bHints.template')}
                        >
                          <HelpCircle className="size-3.5" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-xs">
                        {t('workspaceSandbox.e2bHints.template')}
                      </TooltipContent>
                    </Tooltip>
                  </div>
                  <Input
                    id="e2b-template"
                    value={e2bDraft.template}
                    placeholder="base"
                    onChange={(event) =>
                      editE2b('template', event.target.value)
                    }
                    disabled={
                      savingSandbox ||
                      checkingSandbox ||
                      testingE2b ||
                      !canUpdate ||
                      !e2bConfigurable
                    }
                  />
                </div>
              </div>
            )}

            {showE2bFeedback && (
              <div className="space-y-1 text-xs text-muted-foreground">
                {e2bReady && !platformSelected && (
                  <p className="text-emerald-600 dark:text-emerald-400">
                    {t('workspaceSandbox.templateVerified')}
                  </p>
                )}
                {!platformSelected &&
                  selectedEnvironment?.template_validation ===
                    'unsupported' && (
                    <p role="status">
                      {t('workspaceSandbox.queryUnsupported')}
                    </p>
                  )}
                {!e2bReady &&
                  selectedReasonText &&
                  selectedEnvironment?.reason !== 'missing_credentials' &&
                  selectedEnvironment?.reason !== 'not_checked' && (
                    <p role="status" className="text-destructive">
                      {selectedReasonText}
                    </p>
                  )}
              </div>
            )}
          </section>
        )}

        {/* Collapsible grouped resource & runtime limits */}
        <section hidden={!sandbox} className="rounded-lg border">
          <div className="flex items-center justify-between gap-3 px-4 py-3">
            <div className="min-w-0 space-y-0.5">
              <div className="flex items-center gap-1.5">
                <h3 className="text-sm font-semibold">
                  {t('workspaceSandbox.limitsTitle')}
                </h3>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <button
                      type="button"
                      className="inline-flex text-muted-foreground transition-colors hover:text-foreground"
                      aria-label={t('workspaceSandbox.limitsHelp')}
                    >
                      <HelpCircle className="size-3.5" />
                    </button>
                  </TooltipTrigger>
                  <TooltipContent className="max-w-xs">
                    {t('workspaceSandbox.limitsHelp')}
                  </TooltipContent>
                </Tooltip>
              </div>
              {!limitsExpanded && limitSummaryParts.length > 0 && (
                <p className="truncate text-xs text-muted-foreground">
                  {limitSummaryParts.join(' · ')}
                </p>
              )}
            </div>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 shrink-0 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground"
              aria-expanded={limitsExpanded}
              onClick={() => setLimitsExpanded((prev) => !prev)}
            >
              {limitsExpanded
                ? t('workspaceSandbox.collapseLimits')
                : t('workspaceSandbox.customizeLimits')}
              {limitsExpanded ? (
                <ChevronDown className="size-3.5" />
              ) : (
                <ChevronRight className="size-3.5" />
              )}
            </Button>
          </div>

          {(limitsExpanded || invalidLimits) && (
            <div className="space-y-4 border-t px-4 py-4">
              <div className="space-y-2.5">
                <h4 className="text-xs font-medium text-muted-foreground">
                  {t('workspaceSandbox.limitGroups.perSandbox')}
                </h4>
                <div className="grid gap-x-4 gap-y-3 sm:grid-cols-2">
                  {PER_SANDBOX_LIMIT_FIELDS.map((key) => renderLimitField(key))}
                </div>
              </div>

              <div className="space-y-2.5 border-t pt-3.5">
                <h4 className="text-xs font-medium text-muted-foreground">
                  {t('workspaceSandbox.limitGroups.runtimePolicy')}
                </h4>
                <div className="grid gap-x-4 gap-y-3 sm:grid-cols-2">
                  {RUNTIME_POLICY_LIMIT_FIELDS.map((key) =>
                    renderLimitField(key),
                  )}
                </div>
              </div>

              {invalidLimits && (
                <p role="alert" className="text-xs text-destructive">
                  {t('workspaceSandbox.invalidLimits')}
                </p>
              )}
            </div>
          )}
        </section>
      </PanelBody>

      <div
        hidden={!sandbox}
        className="flex shrink-0 items-center justify-between gap-3 border-t px-3 py-3 sm:px-6"
      >
        <div className="min-w-0 truncate text-xs text-muted-foreground">
          {invalidLimits ? (
            <span className="text-destructive">
              {t('workspaceSandbox.invalidLimits')}
            </span>
          ) : backendSaveBlocked && selectedReasonText ? (
            selectedReasonText
          ) : sandboxDirty ? (
            t('workspaceSandbox.unsavedChanges')
          ) : (
            ''
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {sandboxDirty && (
            <Button
              size="sm"
              variant="outline"
              disabled={savingSandbox || checkingSandbox || testingE2b}
              onClick={() => sandbox && resetSandboxDraft(sandbox)}
            >
              {t('workspaceSandbox.cancel')}
            </Button>
          )}
          <Button
            size="sm"
            onClick={saveSandbox}
            disabled={
              busy ||
              !sandboxDirty ||
              !canUpdate ||
              !selectedEnvironment ||
              invalidLimits ||
              backendSaveBlocked
            }
          >
            {savingSandbox && <Loader2 className="size-3.5 animate-spin" />}
            {switchingBackend
              ? t('workspaceSandbox.saveAndSwitch', {
                  backend: draftBackendLabel,
                })
              : t('workspaceSandbox.saveConfig')}
          </Button>
        </div>
      </div>
    </>
  );
}
