import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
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

import { Alert, AlertDescription } from '@/components/ui/alert';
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
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';
import type {
  CurrentWorkspace,
  E2BConfigInput,
  WorkspaceLimits,
  WorkspaceSandboxSettings,
} from '@/app/infra/entities/workspace';
import { backendClient, systemInfo } from '@/app/infra/http';
import {
  PanelBody,
  SettingRow,
  SettingsGroup,
} from '@/app/home/components/settings-dialog/panel-layout';

interface ExecutionEnvironmentPanelProps {
  active: boolean;
}

type SandboxBackend = WorkspaceSandboxSettings['backends'][number];
type PlatformSandbox = NonNullable<
  WorkspaceSandboxSettings['platform_sandbox']
>;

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

const E2B_FIELDS = [
  {
    key: 'api_url',
    id: 'e2b-api-url',
    type: 'url',
    label: 'apiUrl',
    hint: 'apiUrl',
  },
  {
    key: 'sandbox_url',
    id: 'e2b-sandbox-url',
    type: 'url',
    label: 'sandboxUrl',
    hint: 'sandboxUrl',
  },
  {
    key: 'api_key',
    id: 'e2b-api-key',
    type: 'password',
    label: null,
    hint: 'apiKey',
  },
  {
    key: 'template',
    id: 'e2b-template',
    type: 'text',
    label: 'template',
    hint: 'template',
  },
] as const;

const DEFAULT_E2B_API_URL = 'https://api.e2b.app';
const DEFAULT_E2B_SANDBOX_URL = 'https://sandbox.e2b.app';
const CREDITS_PER_DISPLAY_CREDIT = 5000;

/** Backends the deployment policy forbids are not choices, so they are not shown. */
function visibleBackends(
  settings: Pick<WorkspaceSandboxSettings, 'backends'> &
    Partial<Pick<WorkspaceSandboxSettings, 'platform_sandbox'>>,
) {
  const platformBackend = settings.platform_sandbox?.backend;
  return settings.backends
    .filter((item) => item.reason !== 'policy_restricted')
    .sort(
      (a, b) =>
        Number(b.name === platformBackend) - Number(a.name === platformBackend),
    );
}

function BackendIcon({ name }: { name: string }) {
  switch (name) {
    case 'nsjail':
      return <Shield className="size-4" />;
    case 'e2b':
    case 'opensandbox':
      return <Cloud className="size-4" />;
    default:
      return <Container className="size-4" />;
  }
}

function PlatformBilling({ ps }: { ps: PlatformSandbox }) {
  const { t } = useTranslation();
  const memoryMb = Math.max(
    256,
    Math.round(ps.default_cpus * ps.memory_mb_per_vcpu),
  );
  const gib = memoryMb / 1024;
  const rate =
    (ps.default_cpus * ps.credits_per_vcpu_second +
      gib * ps.credits_per_gib_second) /
    CREDITS_PER_DISPLAY_CREDIT;
  const minBalance = ps.min_balance_credits / CREDITS_PER_DISPLAY_CREDIT;
  const notice = ps.display_notice?.trim() || '';
  const rulesUrl = ps.billing_rules_url?.trim() || '';
  const safeRulesUrl =
    rulesUrl.startsWith('https://') || rulesUrl.startsWith('http://')
      ? rulesUrl
      : '';
  return (
    <SettingsGroup title={t('workspaceSandbox.billingTitle')}>
      <SettingRow
        label={t('workspaceSandbox.e2bModes.platformSummary', {
          cpus: ps.default_cpus,
          gib: Number(gib.toFixed(3)),
          perSec: Number(rate.toPrecision(6)),
          perHour: (rate * 3600).toFixed(2),
        })}
        description={
          <>
            <p>
              {t(
                ps.backend === 'opensandbox'
                  ? 'workspaceSandbox.e2bModes.openSandboxPolicy'
                  : 'workspaceSandbox.e2bModes.platformPolicy',
                { minSeconds: ps.min_charge_seconds, minBalance },
              )}
            </p>
            {notice && <p>{notice}</p>}
          </>
        }
      >
        {safeRulesUrl && (
          <Button variant="link" size="sm" className="h-auto p-0" asChild>
            <a href={safeRulesUrl} target="_blank" rel="noopener noreferrer">
              {t('workspaceSandbox.e2bModes.billingRulesLink')}
              <ExternalLink className="size-3" />
            </a>
          </Button>
        )}
      </SettingRow>
    </SettingsGroup>
  );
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
  const detectedBackends = sandbox
    ? visibleBackends({
        ...detection,
        platform_sandbox: sandbox.platform_sandbox,
      })
    : [];
  const [e2bDraft, setE2bDraft] = useState<E2BConfigInput>({
    api_url: DEFAULT_E2B_API_URL,
    sandbox_url: DEFAULT_E2B_SANDBOX_URL,
    api_key: '',
    template: 'base',
  });
  const [limitDraft, setLimitDraft] = useState<Record<string, string>>({});
  const [e2bReady, setE2bReady] = useState(false);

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
      const choices = visibleBackends(settings);
      setLimitDraft(
        Object.fromEntries(
          LIMIT_FIELDS.map((key) => [key, getBaselineLimitText(settings, key)]),
        ),
      );
      setDraftBackend(
        choices.some((item) => item.name === settings.effective_backend)
          ? settings.effective_backend || ''
          : choices[0]?.name || '',
      );
      setDetection(settings);
      setCheckFailed(false);
      setE2bDraft({
        api_url: settings.e2b?.api_url || DEFAULT_E2B_API_URL,
        sandbox_url: settings.e2b?.sandbox_url || DEFAULT_E2B_SANDBOX_URL,
        template: settings.e2b?.template || 'base',
        api_key: '',
      });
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
  // Fields the backend or deployment policy does not let a Workspace change
  // are hidden rather than shown disabled.
  const limitSupported = (key: keyof WorkspaceLimits) =>
    Boolean(selectedEnvironment?.limit_capabilities?.[key]);
  const editableLimitFields = LIMIT_FIELDS.filter(limitSupported);

  const getEffectiveMax = (key: keyof WorkspaceLimits): number | undefined => {
    const cap = sandbox?.limit_caps?.[key];
    const protocolMax = PROTOCOL_MAX_LIMITS[key];
    if (cap != null && protocolMax != null) {
      return Math.min(cap, protocolMax);
    }
    return cap ?? protocolMax;
  };

  const invalidLimits = editableLimitFields.some((key) => {
    const text = limitDraft[key] || '';
    if (!text) return false;
    const value = Number(text);
    const maxAllowed = getEffectiveMax(key);
    return (
      !Number.isFinite(value) ||
      value < (key === 'cpus' ? 0.1 : key === 'memory_mb' ? 32 : 1) ||
      (key !== 'cpus' && !Number.isInteger(value)) ||
      (maxAllowed !== undefined && value > maxAllowed)
    );
  });

  const limitsDirty = editableLimitFields.some((key) => {
    const current = (limitDraft[key] || '').trim();
    const baseline = getBaselineLimitText(sandbox, key).trim();
    if (current === baseline) return false;
    if (current && baseline && Number(current) === Number(baseline)) {
      return false;
    }
    return true;
  });

  const platform = sandbox?.platform_sandbox;
  const cloud = systemInfo.deployment_mode === 'cloud';
  const switchingBackend =
    Boolean(draftBackend) &&
    (draftBackend !== (sandbox?.effective_backend || '') ||
      (platform?.backend === draftBackend &&
        platform.requires_confirmation === true));

  // On Cloud an E2B choice is always the Workspace's own account; the
  // platform-metered sandbox is a separate backend.
  const targetSource =
    draftBackend === 'e2b' && platform ? ('workspace' as const) : undefined;

  const e2bFieldsDirty =
    draftBackend === 'e2b' &&
    (e2bDraft.api_url !== (sandbox?.e2b?.api_url || DEFAULT_E2B_API_URL) ||
      e2bDraft.sandbox_url !==
        (sandbox?.e2b?.sandbox_url || DEFAULT_E2B_SANDBOX_URL) ||
      e2bDraft.template !== (sandbox?.e2b?.template || 'base') ||
      Boolean(e2bDraft.api_key));

  const e2bPayload =
    draftBackend === 'e2b' &&
    (e2bFieldsDirty || !sandbox?.e2b?.api_key_configured)
      ? e2bDraft
      : undefined;

  const sandboxDirty = limitsDirty || switchingBackend || e2bFieldsDirty;

  const e2bMissingKey =
    draftBackend === 'e2b' &&
    !sandbox?.e2b?.api_key_configured &&
    !e2bDraft.api_key?.trim();
  const e2bConfigurable = sandbox?.e2b_configurable !== false;
  const e2bFailedCheck =
    draftBackend === 'e2b' &&
    selectedEnvironment?.available === false &&
    selectedEnvironment?.reason !== 'not_checked' &&
    selectedEnvironment?.reason !== 'missing_credentials';
  const backendSaveBlocked =
    draftBackend === 'e2b'
      ? !e2bConfigurable || e2bMissingKey || e2bFailedCheck
      : selectedEnvironment?.available === false;

  const busy = loading || savingSandbox || checkingSandbox || testingE2b;
  const e2bInputsDisabled =
    savingSandbox || checkingSandbox || testingE2b || !canUpdate;

  const limitSummary = useMemo(() => {
    const readVal = (key: keyof WorkspaceLimits) =>
      (limitDraft[key] || '').trim();
    const summaryKeys: [keyof WorkspaceLimits, string][] = [
      ['cpus', 'cpus'],
      ['memory_mb', 'memory'],
      ['workspace_quota_mb', 'quota'],
      ['timeout_sec', 'timeout'],
      ['idle_ttl_sec', 'idle'],
      ['max_sessions', 'sessions'],
    ];
    return summaryKeys
      .filter(([key]) => limitSupported(key) && readVal(key))
      .map(([key, label]) =>
        t(`workspaceSandbox.limitSummary.${label}`, { value: readVal(key) }),
      )
      .join(' · ');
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
          : testRun
            ? await backendClient.testWorkspaceSandbox(e2bDraft, targetSource)
            : draftBackend === 'e2b' && sandboxDirty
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
            item.name === 'e2b' && item.available && item.template_validated,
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

  const selfHosted = !cloud && workspaceInfo?.workspace.source === 'local';
  const noBackends = detectedBackends.length === 0;
  const allUnavailable = detectedBackends.every((item) => !item.available);
  const savedUnavailable =
    !checkFailed &&
    Boolean(sandbox?.backend) &&
    !sandbox?.backends.some(
      (item) => item.name === sandbox.backend && item.available,
    );

  const backendLabel = (name: string) =>
    platform?.backend === name && platform.display_name?.trim()
      ? platform.display_name.trim()
      : SANDBOX_LABELS[name] || name;
  const backendDescription = (name: string) => {
    if (platform?.backend === name && platform.display_description?.trim()) {
      return platform.display_description.trim();
    }
    const key =
      name === 'e2b' && cloud
        ? 'workspaceSandbox.backendDescriptions.e2bWorkspace'
        : name === 'opensandbox' && cloud
          ? 'workspaceSandbox.backendDescriptions.platform'
          : `workspaceSandbox.backendDescriptions.${name}`;
    return t(key, { defaultValue: '' });
  };

  const reasonText = (item: SandboxBackend) =>
    t(`workspaceSandbox.reasons.${item.reason || 'environment_unavailable'}`);
  const selectedReasonText =
    selectedEnvironment && !selectedEnvironment.available
      ? reasonText(selectedEnvironment)
      : null;
  const showE2bError =
    !e2bReady &&
    selectedReasonText &&
    selectedEnvironment?.reason !== 'missing_credentials' &&
    selectedEnvironment?.reason !== 'not_checked';

  const testButton = (disabled: boolean) => (
    <Button
      variant="outline"
      size="sm"
      onClick={() => refreshSandbox(true)}
      disabled={disabled}
    >
      {testingE2b ? (
        <Loader2 className="size-3.5 animate-spin" />
      ) : (
        <Play className="size-3.5" />
      )}
      {t('workspaceSandbox.testConnection')}
    </Button>
  );

  function renderBackendOption(item: SandboxBackend) {
    const id = `sandbox-backend-${item.name}`;
    const description = backendDescription(item.name);
    const pending =
      !item.available &&
      (item.reason === 'missing_credentials' || item.reason === 'not_checked');
    return (
      <Label
        key={item.name}
        htmlFor={id}
        className={cn(
          'flex cursor-pointer items-start gap-3 px-4 py-3.5 font-normal transition-colors hover:bg-muted/40',
          'has-[[data-state=checked]]:bg-primary/[0.04] has-[:disabled]:cursor-not-allowed',
        )}
      >
        <RadioGroupItem id={id} value={item.name} className="mt-0.5" />
        <span className="mt-0.5 text-muted-foreground">
          <BackendIcon name={item.name} />
        </span>
        <span className="min-w-0 flex-1 space-y-1">
          <span className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium">
              {backendLabel(item.name)}
            </span>
            {sandbox?.effective_backend === item.name && (
              <Badge
                variant="secondary"
                className="bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
              >
                {t('workspaceSandbox.activeBadge')}
              </Badge>
            )}
          </span>
          {description && (
            <span className="block text-xs text-muted-foreground">
              {description}
            </span>
          )}
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
            <span className="inline-flex items-center gap-1.5">
              <span
                className={cn(
                  'size-1.5 shrink-0 rounded-full',
                  item.available
                    ? 'bg-emerald-500'
                    : pending
                      ? 'bg-amber-500'
                      : 'bg-destructive/70',
                )}
              />
              {item.available
                ? t('workspaceSandbox.available')
                : reasonText(item)}
            </span>
            {item.managed_processes === false && (
              <span>· {t('workspaceSandbox.noStdioMcpShort')}</span>
            )}
          </span>
        </span>
      </Label>
    );
  }

  function renderLimitField(key: keyof WorkspaceLimits) {
    const id = `sandbox-limit-${key}`;
    const cap = sandbox?.limit_caps?.[key];
    const defaultVal = sandbox?.limit_defaults?.[key];
    return (
      <SettingRow
        key={key}
        labelId={`${id}-label`}
        label={
          <label htmlFor={id}>{t(`workspaceSandbox.limitLabels.${key}`)}</label>
        }
        description={
          <>
            <p>{t(`workspaceSandbox.limitHints.${key}`)}</p>
            {cap != null && (
              <p>{t('workspaceSandbox.limitMax', { value: cap })}</p>
            )}
          </>
        }
      >
        <Input
          id={id}
          type="number"
          className="w-32"
          value={limitDraft[key] || ''}
          placeholder={
            defaultVal != null ? String(defaultVal) : t('cloudPlans.unlimited')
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
          disabled={busy || !canUpdate}
        />
      </SettingRow>
    );
  }

  const perSandboxFields = PER_SANDBOX_LIMIT_FIELDS.filter(limitSupported);
  const runtimeFields = RUNTIME_POLICY_LIMIT_FIELDS.filter(limitSupported);

  return (
    <>
      <PanelBody className="space-y-6">
        {savedUnavailable && !noBackends && (
          <Alert variant="destructive" role="status">
            <AlertCircle />
            <AlertDescription>
              {t('workspaceSandbox.unavailable')}
            </AlertDescription>
          </Alert>
        )}

        {checkFailed && (
          <Alert variant="destructive">
            <AlertCircle />
            <AlertDescription>
              {t('workspaceSandbox.loadFailed')}
            </AlertDescription>
          </Alert>
        )}

        <SettingsGroup
          title={t('workspaceSandbox.selectTitle')}
          description={t('workspaceSandbox.description')}
          actions={
            <Button
              variant="ghost"
              size="sm"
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
          }
        >
          {noBackends && checkFailed ? (
            <p className="px-4 py-6 text-center text-xs text-muted-foreground">
              {t('workspaceSandbox.cloudHint')}
            </p>
          ) : noBackends ? (
            <div role="status" className="space-y-1 px-4 py-6 text-center">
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
          ) : (
            <RadioGroup
              value={draftBackend}
              onValueChange={setDraftBackend}
              disabled={savingSandbox || !canUpdate}
              aria-label={t('workspaceSandbox.label')}
              className="gap-0 divide-y"
            >
              {detectedBackends.map(renderBackendOption)}
            </RadioGroup>
          )}
          {!checkFailed &&
            !noBackends &&
            allUnavailable &&
            !sandbox?.backend && (
              <p
                role="status"
                className="px-4 py-3 text-xs text-muted-foreground"
              >
                {t('workspaceSandbox.noEnvironment')}
              </p>
            )}
        </SettingsGroup>

        {platform?.ready && platform.backend === selectedEnvironment?.name && (
          <PlatformBilling ps={platform} />
        )}

        {selectedEnvironment?.name !== 'e2b' &&
          selectedEnvironment?.capabilities?.execution_probe && (
            <SettingsGroup>
              <SettingRow
                label={t('workspaceSandbox.testConnection')}
                description={
                  <span role="status">
                    {selectedEnvironment.probe
                      ? `${t(selectedEnvironment.probe.ok ? 'workspaceSandbox.connectionOk' : 'workspaceSandbox.reasons.probe_failed')} · ${selectedEnvironment.probe.duration_ms} ms`
                      : t('workspaceSandbox.testRunCost')}
                  </span>
                }
              >
                {testButton(
                  busy ||
                    !canUpdate ||
                    (!selectedEnvironment.available &&
                      !selectedEnvironment.probe),
                )}
              </SettingRow>
            </SettingsGroup>
          )}

        {selectedEnvironment?.name === 'e2b' && e2bConfigurable && (
          <SettingsGroup
            title={
              <span className="flex items-center gap-2">
                {t(
                  cloud
                    ? 'workspaceSandbox.configureE2bWorkspace'
                    : 'workspaceSandbox.configureE2b',
                )}
                {e2bReady && (
                  <Badge
                    variant="secondary"
                    className="bg-emerald-500/10 font-normal text-emerald-700 dark:text-emerald-300"
                  >
                    <CheckCircle2 />
                    {t('workspaceSandbox.connectionOk')}
                  </Badge>
                )}
              </span>
            }
            description={`${t('workspaceSandbox.checkHint')} ${t('workspaceSandbox.testRunCost')}`}
            actions={testButton(busy || !canUpdate || e2bMissingKey)}
          >
            <div className="grid gap-4 p-4 sm:grid-cols-2">
              {E2B_FIELDS.map((field) => (
                <div key={field.key} className="space-y-1.5">
                  <div className="flex items-center gap-1">
                    <Label htmlFor={field.id}>
                      {field.label
                        ? t(`workspaceSandbox.${field.label}`)
                        : 'API Key'}
                    </Label>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon"
                          className="size-5 text-muted-foreground"
                          aria-label={t(
                            `workspaceSandbox.e2bHints.${field.hint}`,
                          )}
                        >
                          <HelpCircle className="size-3.5" />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-xs">
                        {t(`workspaceSandbox.e2bHints.${field.hint}`)}
                      </TooltipContent>
                    </Tooltip>
                  </div>
                  <Input
                    id={field.id}
                    type={field.type}
                    autoComplete={
                      field.key === 'api_key' ? 'new-password' : undefined
                    }
                    value={e2bDraft[field.key] || ''}
                    placeholder={
                      field.key === 'api_key'
                        ? t(
                            sandbox?.e2b?.api_key_configured
                              ? 'workspaceSandbox.keyConfigured'
                              : 'workspaceSandbox.keyRequired',
                          )
                        : field.key === 'api_url'
                          ? DEFAULT_E2B_API_URL
                          : field.key === 'sandbox_url'
                            ? DEFAULT_E2B_SANDBOX_URL
                            : 'base'
                    }
                    onChange={(event) => editE2b(field.key, event.target.value)}
                    disabled={e2bInputsDisabled}
                  />
                </div>
              ))}
            </div>
            {(e2bReady ||
              selectedEnvironment.template_validation === 'unsupported' ||
              showE2bError) && (
              <div className="space-y-1 px-4 py-3 text-xs" role="status">
                {e2bReady && (
                  <p className="text-emerald-600 dark:text-emerald-400">
                    {t('workspaceSandbox.templateVerified')}
                  </p>
                )}
                {selectedEnvironment.template_validation === 'unsupported' && (
                  <p className="text-muted-foreground">
                    {t('workspaceSandbox.queryUnsupported')}
                  </p>
                )}
                {showE2bError && (
                  <p className="text-destructive">{selectedReasonText}</p>
                )}
              </div>
            )}
          </SettingsGroup>
        )}

        {sandbox && editableLimitFields.length > 0 && (
          <Collapsible
            open={limitsExpanded || invalidLimits}
            onOpenChange={setLimitsExpanded}
            asChild
          >
            <SettingsGroup>
              <SettingRow
                label={t('workspaceSandbox.limitsTitle')}
                description={
                  limitsExpanded || invalidLimits
                    ? t('workspaceSandbox.limitsHelp')
                    : limitSummary || t('workspaceSandbox.limitsHelp')
                }
              >
                <CollapsibleTrigger asChild>
                  <Button variant="ghost" size="sm">
                    {limitsExpanded
                      ? t('workspaceSandbox.collapseLimits')
                      : t('workspaceSandbox.customizeLimits')}
                    <ChevronDown
                      className={cn(
                        'size-3.5 transition-transform',
                        limitsExpanded && 'rotate-180',
                      )}
                    />
                  </Button>
                </CollapsibleTrigger>
              </SettingRow>
              <CollapsibleContent className="divide-y">
                {perSandboxFields.length > 0 && runtimeFields.length > 0 && (
                  <p className="bg-muted/30 px-4 py-2 text-xs font-medium text-muted-foreground">
                    {t('workspaceSandbox.limitGroups.perSandbox')}
                  </p>
                )}
                {perSandboxFields.map(renderLimitField)}
                {perSandboxFields.length > 0 && runtimeFields.length > 0 && (
                  <p className="bg-muted/30 px-4 py-2 text-xs font-medium text-muted-foreground">
                    {t('workspaceSandbox.limitGroups.runtimePolicy')}
                  </p>
                )}
                {runtimeFields.map(renderLimitField)}
                {invalidLimits && (
                  <p
                    role="alert"
                    className="px-4 py-3 text-xs text-destructive"
                  >
                    {t('workspaceSandbox.invalidLimits')}
                  </p>
                )}
              </CollapsibleContent>
            </SettingsGroup>
          </Collapsible>
        )}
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
                  backend: backendLabel(draftBackend),
                })
              : t('workspaceSandbox.saveConfig')}
          </Button>
        </div>
      </div>
    </>
  );
}
