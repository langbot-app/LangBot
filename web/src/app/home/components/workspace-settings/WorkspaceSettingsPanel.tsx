import { ClockIcon, GlobeIcon, DesktopIcon } from '@radix-ui/react-icons';
import AssistantSettingsPanel from './AssistantSettingsPanel';
import { TimezonePicker } from '@/app/home/schedules/parts';
import { localTimezone } from '@/app/home/schedules/helpers';
import { lazy, Suspense, useCallback, useEffect, useState } from 'react';
import { ArrowRight, Cloud, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import type { CurrentWorkspace } from '@/app/infra/entities/workspace';
import { backendClient, systemInfo } from '@/app/infra/http';
import {
  PanelBody,
  SettingRow,
  SettingsGroup,
} from '@/app/home/components/settings-dialog/panel-layout';
import WorkspacePlanBadge from './WorkspacePlanBadge';
import { WorkspaceDailyMessageQuota } from '@/app/home/components/workspace-quota/DailyMessageQuotaMeter';

const CloudPlansDialog = lazy(() => import('./CloudPlansDialog'));

const MESSAGE_LANGUAGES: Record<string, string> = {
  en_US: 'English',
  zh_Hans: '简体中文',
  zh_Hant: '繁體中文',
  ja_JP: '日本語',
  es_ES: 'Español',
  ru_RU: 'Русский',
  th_TH: 'ไทย',
  vi_VN: 'Tiếng Việt',
  pt_BR: 'Português (Brasil)',
  ko_KR: '한국어',
};

/** The current Workspace and its plan; opens the plan comparison on Cloud. */
export function useWorkspaceInfo(active: boolean) {
  const [workspaceInfo, setWorkspaceInfo] = useState<CurrentWorkspace | null>(
    null,
  );
  const [plansOpen, setPlansOpen] = useState(false);
  const reload = useCallback(async () => {
    const current = await backendClient.getCurrentWorkspace();
    setWorkspaceInfo(current);
    return current;
  }, []);
  useEffect(() => {
    if (active) void reload().catch(() => undefined);
  }, [active, reload]);
  const isCloudProjection =
    workspaceInfo?.workspace.source === 'cloud_projection';
  const plansDialog = isCloudProjection && workspaceInfo && plansOpen && (
    <Suspense fallback={null}>
      <CloudPlansDialog
        key={workspaceInfo.workspace.uuid}
        open={plansOpen}
        onOpenChange={setPlansOpen}
        workspace={workspaceInfo}
        spaceURL={systemInfo.cloud_service_url}
      />
    </Suspense>
  );
  return {
    workspaceInfo,
    reload,
    isCloudProjection,
    permissions: new Set(workspaceInfo?.permissions ?? []),
    openPlans: () => setPlansOpen(true),
    plansDialog,
  };
}

/** General: who this Workspace is, its plan, and the language and time it speaks in. */
export default function WorkspaceSettingsPanel({
  active,
  focusAssistant,
}: {
  active: boolean;
  focusAssistant: boolean;
}) {
  const { t } = useTranslation();
  const {
    workspaceInfo,
    isCloudProjection,
    permissions,
    openPlans,
    plansDialog,
  } = useWorkspaceInfo(active);
  const canUpdate = permissions.has('workspace.update');
  const [messageLanguage, setMessageLanguage] = useState('en_US');
  const [supportedLanguages, setSupportedLanguages] = useState<string[]>([]);
  const [savingLanguage, setSavingLanguage] = useState(false);
  const [timezone, setTimezone] = useState<{
    timezone: string;
    configured: boolean;
  } | null>(null);
  const [savingTimezone, setSavingTimezone] = useState(false);

  useEffect(() => {
    if (!active) return;
    let current = true;
    Promise.all([
      backendClient.getWorkspaceLanguage(),
      backendClient.getWorkspaceTimezone().catch(() => null),
    ])
      .then(([language, zone]) => {
        if (!current) return;
        setMessageLanguage(language.language);
        setSupportedLanguages(language.supported_languages);
        setTimezone(zone);
      })
      .catch(() => current && toast.error(t('workspace.loadFailed')));
    return () => {
      current = false;
    };
  }, [active, t]);

  async function saveTimezone(value: string) {
    setSavingTimezone(true);
    try {
      setTimezone(await backendClient.setWorkspaceTimezone(value));
      toast.success(t('workspaceTimezone.saved'));
    } catch {
      toast.error(t('workspaceTimezone.saveFailed'));
    } finally {
      setSavingTimezone(false);
    }
  }

  async function saveLanguage(locale: string) {
    setSavingLanguage(true);
    try {
      const result = await backendClient.setWorkspaceLanguage(locale);
      setMessageLanguage(result.language);
      toast.success(t('workspaceLanguage.saved'));
    } catch {
      toast.error(t('workspaceLanguage.saveFailed'));
    } finally {
      setSavingLanguage(false);
    }
  }

  if (!workspaceInfo) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );
  }
  const name = workspaceInfo.workspace.name || t('workspace.title');
  const local = localTimezone();

  return (
    <>
      <PanelBody className="space-y-5">
        <SettingsGroup data-testid="workspace-identity">
          <div className="flex flex-col gap-3 px-4 py-4 sm:flex-row sm:items-center">
            <div className="flex min-w-0 flex-1 items-center gap-3">
              <div
                aria-hidden="true"
                className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-base font-semibold text-primary"
              >
                {name.trim().charAt(0).toUpperCase()}
              </div>
              <div className="min-w-0 space-y-0.5">
                <div className="flex min-w-0 items-center gap-2">
                  <p className="truncate text-sm font-semibold">{name}</p>
                  <Badge
                    variant="secondary"
                    className="shrink-0 text-[11px] font-normal"
                  >
                    {t(`workspace.roles.${workspaceInfo.membership.role}`)}
                  </Badge>
                </div>
                <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  {isCloudProjection ? (
                    <Cloud className="size-4" />
                  ) : (
                    <DesktopIcon />
                  )}
                  {isCloudProjection
                    ? 'LangBot Cloud'
                    : t('settingsDialog.selfHosted')}
                </span>
              </div>
            </div>
            {isCloudProjection && (
              <div className="flex items-center gap-3 sm:justify-end">
                <WorkspacePlanBadge planName={workspaceInfo.plan_name} />
                <Button size="sm" variant="outline" onClick={openPlans}>
                  {t('cloudPlans.title')}
                  <ArrowRight className="size-3.5" />
                </Button>
              </div>
            )}
          </div>
        </SettingsGroup>

        <WorkspaceDailyMessageQuota onUpgrade={openPlans} />

        <SettingsGroup title={t('workspaceSettings.preferences')}>
          <SettingRow
            labelId="workspace-language-label"
            label={
              <span className="flex items-center gap-2">
                <GlobeIcon />
                {t('workspaceLanguage.label')}
              </span>
            }
            hint={t('workspaceLanguage.description')}
          >
            <Select
              value={messageLanguage}
              onValueChange={saveLanguage}
              disabled={savingLanguage || !canUpdate}
            >
              <SelectTrigger
                className="w-full sm:w-52"
                aria-labelledby="workspace-language-label"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {supportedLanguages.map((locale) => (
                  <SelectItem key={locale} value={locale}>
                    {MESSAGE_LANGUAGES[locale] || locale}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </SettingRow>
          <div data-testid="workspace-timezone">
            <SettingRow
              labelId="workspace-timezone-label"
              label={
                <span className="flex items-center gap-2">
                  <ClockIcon />
                  {t('workspaceTimezone.label')}
                </span>
              }
              hint={t('workspaceTimezone.description')}
              description={
                <>
                  {timezone && !timezone.configured && (
                    <span className="mt-1 block text-amber-700 dark:text-amber-400">
                      {t('settingsDialog.defaultTimezone')}
                      {local !== timezone.timezone && canUpdate && (
                        <Button
                          type="button"
                          variant="link"
                          size="sm"
                          className="ml-1 h-auto p-0 text-xs"
                          disabled={savingTimezone}
                          onClick={() => void saveTimezone(local)}
                        >
                          {t('workspaceTimezone.useLocal', { timezone: local })}
                        </Button>
                      )}
                    </span>
                  )}
                </>
              }
            >
              <div className="w-full sm:w-52">
                <TimezonePicker
                  value={timezone?.timezone ?? 'UTC'}
                  onChange={(value) => void saveTimezone(value)}
                  disabled={savingTimezone || !timezone || !canUpdate}
                />
              </div>
            </SettingRow>
          </div>
        </SettingsGroup>
        {permissions.has('resource.view') && (
          <AssistantSettingsPanel active={active} focus={focusAssistant} />
        )}
      </PanelBody>
      {plansDialog}
    </>
  );
}
