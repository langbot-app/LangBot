import { useEffect, useState } from 'react';
import { CircleCheck, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type {
  SearchServiceProvider,
  SearchServiceSettings,
} from '@/app/infra/entities/api';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import {
  PanelBody,
  SettingRow,
  SettingsGroup,
} from '@/app/home/components/settings-dialog/panel-layout';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

const SECRET_MASK = '***';

function errorText(error: unknown, fallback: string) {
  const msg = (error as { msg?: unknown })?.msg;
  return typeof msg === 'string' && msg ? msg : fallback;
}

/** External services the Workspace calls on its members' behalf. */
export default function ServicesPanel({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const canManage = (useCurrentWorkspace()?.permissions ?? []).includes(
    'workspace.update',
  );
  const [saved, setSaved] = useState<SearchServiceSettings | null>(null);
  const [failed, setFailed] = useState(false);
  const [provider, setProvider] = useState<SearchServiceProvider>('space');
  const [apiKey, setApiKey] = useState('');
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [tested, setTested] = useState(false);

  function load(settings: SearchServiceSettings) {
    setSaved(settings);
    setProvider(settings.services.search.provider);
    setApiKey('');
    setTested(false);
  }

  useEffect(() => {
    if (!active) return;
    let current = true;
    setFailed(false);
    backendClient
      .getSearchServiceSettings()
      .then((result) => current && load(result))
      .catch(() => current && setFailed(true));
    return () => {
      current = false;
    };
  }, [active]);

  if (failed) {
    return (
      <div className="flex flex-1 items-center justify-center text-sm text-muted-foreground">
        {t('workspaceServices.loadFailed')}
      </div>
    );
  }
  if (!saved) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );
  }

  const search = saved.services.search;
  const hasSavedKey = search.api_key === SECRET_MASK;
  const dirty = provider !== search.provider || apiKey.trim() !== '';
  const needsKey = provider === 'deepseek' && !hasSavedKey && !apiKey.trim();

  async function save() {
    setSaving(true);
    try {
      load(
        await backendClient.setSearchServiceSettings(
          provider,
          apiKey.trim() ? apiKey.trim() : undefined,
        ),
      );
      toast.success(t('workspaceServices.saved'));
    } catch (error) {
      toast.error(errorText(error, t('workspaceServices.saveFailed')));
    } finally {
      setSaving(false);
    }
  }

  async function test() {
    setTesting(true);
    setTested(false);
    try {
      await backendClient.testSearchService();
      setTested(true);
      toast.success(t('workspaceServices.search.testPassed'));
    } catch (error) {
      toast.error(errorText(error, t('workspaceServices.search.testFailed')));
    } finally {
      setTesting(false);
    }
  }

  return (
    <PanelBody className="space-y-6">
      <SettingsGroup
        data-testid="workspace-services-search"
        title={t('workspaceServices.search.title')}
        description={t('workspaceServices.search.description')}
      >
        <SettingRow
          labelId="workspace-search-provider-label"
          label={t('workspaceServices.search.provider')}
          description={t(
            provider === 'space'
              ? 'workspaceServices.search.spaceHelp'
              : 'workspaceServices.search.deepseekHelp',
          )}
        >
          <Select
            value={provider}
            onValueChange={(value) =>
              setProvider(value as SearchServiceProvider)
            }
            disabled={saving || !canManage}
          >
            <SelectTrigger
              className="w-full sm:w-48"
              aria-labelledby="workspace-search-provider-label"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="space">
                {t('workspaceServices.search.space')}
              </SelectItem>
              <SelectItem value="deepseek">
                {t('workspaceServices.search.deepseek')}
              </SelectItem>
            </SelectContent>
          </Select>
        </SettingRow>
        {provider === 'deepseek' && (
          <SettingRow
            labelId="workspace-search-key-label"
            label={t('workspaceServices.search.apiKey')}
            description={t(
              hasSavedKey
                ? 'workspaceServices.search.apiKeySaved'
                : 'workspaceServices.search.apiKeyHelp',
            )}
          >
            <Input
              type="password"
              autoComplete="off"
              className="w-full sm:w-64"
              aria-labelledby="workspace-search-key-label"
              placeholder={
                hasSavedKey
                  ? t('workspaceServices.search.apiKeyKeep')
                  : 'sk-...'
              }
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
              disabled={saving || !canManage}
            />
          </SettingRow>
        )}
        {canManage && (
          <SettingRow
            label={t('workspaceServices.search.test')}
            description={t(
              search.provider === 'space'
                ? 'workspaceServices.search.testSpaceHelp'
                : 'workspaceServices.search.testHelp',
            )}
          >
            <div className="flex w-full items-center justify-end gap-2">
              {tested && !dirty && (
                <CircleCheck
                  className="size-4 text-emerald-600"
                  aria-label={t('workspaceServices.search.testPassed')}
                />
              )}
              <Button
                type="button"
                variant="outline"
                disabled={testing || saving || dirty}
                title={
                  dirty ? t('workspaceServices.saveBeforeTest') : undefined
                }
                onClick={() => void test()}
              >
                {testing && <Loader2 className="animate-spin" />}
                {t('workspaceServices.search.testButton')}
              </Button>
              <Button
                type="button"
                disabled={!dirty || needsKey || saving}
                onClick={() => void save()}
              >
                {saving && <Loader2 className="animate-spin" />}
                {t('common.save')}
              </Button>
            </div>
          </SettingRow>
        )}
      </SettingsGroup>
    </PanelBody>
  );
}
