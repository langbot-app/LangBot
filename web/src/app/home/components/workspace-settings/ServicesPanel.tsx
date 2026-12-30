import { useEffect, useState } from 'react';
import { CircleCheck, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type {
  RenderServiceProvider,
  RenderServiceSettings,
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
/** Select values cannot be null; `auto` stands for "let Core choose". */
const AUTO = 'auto';

function errorText(error: unknown, fallback: string) {
  const msg = (error as { msg?: unknown })?.msg;
  return typeof msg === 'string' && msg ? msg : fallback;
}

/** Render errors carry a bare machine code as their message; show the known ones in words. */
const RENDER_ERROR_KEYS: Record<string, string> = {
  render_needs_account: 'workspaceServices.render.errors.needsAccount',
  render_no_credits: 'workspaceServices.render.errors.noCredits',
  render_unavailable: 'workspaceServices.render.errors.unavailable',
  unauthorized: 'workspaceServices.render.errors.unauthorized',
};

function renderErrorKey(error: unknown) {
  const { code, msg } = (error ?? {}) as { code?: unknown; msg?: unknown };
  for (const value of [code, msg]) {
    if (typeof value === 'string' && RENDER_ERROR_KEYS[value]) {
      return RENDER_ERROR_KEYS[value];
    }
  }
  return null;
}

/** Shared Test + Save row; Test is disabled while edits are unsaved, so it always tests what is saved. */
function ActionsRow({
  label,
  description,
  dirty,
  canSave,
  saving,
  onSave,
  onTest,
  testOk,
}: {
  label: string;
  description: string;
  dirty: boolean;
  canSave: boolean;
  saving: boolean;
  onSave: () => Promise<void>;
  onTest: () => Promise<boolean>;
  testOk: string;
}) {
  const { t } = useTranslation();
  const [testing, setTesting] = useState(false);
  const [tested, setTested] = useState(false);
  useEffect(() => {
    if (dirty) setTested(false);
  }, [dirty]);
  return (
    <SettingRow label={label} description={description}>
      <div className="flex w-full items-center justify-end gap-2">
        {tested && !dirty && (
          <CircleCheck
            className="size-4 text-emerald-600"
            aria-label={testOk}
          />
        )}
        <Button
          type="button"
          variant="outline"
          disabled={testing || saving || dirty}
          title={dirty ? t('workspaceServices.saveBeforeTest') : undefined}
          onClick={async () => {
            setTesting(true);
            setTested(false);
            setTested(await onTest());
            setTesting(false);
          }}
        >
          {testing && <Loader2 className="animate-spin" />}
          {t('workspaceServices.testButton')}
        </Button>
        <Button
          type="button"
          disabled={!dirty || !canSave || saving}
          onClick={() => void onSave()}
        >
          {saving && <Loader2 className="animate-spin" />}
          {t('common.save')}
        </Button>
      </div>
    </SettingRow>
  );
}

function SearchServiceGroup({
  initial,
  canManage,
}: {
  initial: SearchServiceSettings;
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const [saved, setSaved] = useState(initial);
  const [provider, setProvider] = useState<SearchServiceProvider>(
    initial.services.search.provider,
  );
  const [apiKey, setApiKey] = useState('');
  const [saving, setSaving] = useState(false);

  const search = saved.services.search;
  const hasSavedKey = search.api_key === SECRET_MASK;
  const dirty = provider !== search.provider || apiKey.trim() !== '';
  const needsKey = provider === 'deepseek' && !hasSavedKey && !apiKey.trim();

  async function save() {
    setSaving(true);
    try {
      const result = await backendClient.setSearchServiceSettings(
        provider,
        apiKey.trim() ? apiKey.trim() : undefined,
      );
      setSaved(result);
      setProvider(result.services.search.provider);
      setApiKey('');
      toast.success(t('workspaceServices.saved'));
    } catch (error) {
      toast.error(errorText(error, t('workspaceServices.saveFailed')));
    } finally {
      setSaving(false);
    }
  }

  async function test() {
    try {
      await backendClient.testSearchService();
      toast.success(t('workspaceServices.search.testPassed'));
      return true;
    } catch (error) {
      toast.error(errorText(error, t('workspaceServices.search.testFailed')));
      return false;
    }
  }

  return (
    <SettingsGroup
      data-testid="workspace-services-search"
      title={t('workspaceServices.search.title')}
      hint={t('workspaceServices.search.description')}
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
          onValueChange={(value) => setProvider(value as SearchServiceProvider)}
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
              hasSavedKey ? t('workspaceServices.search.apiKeyKeep') : 'sk-...'
            }
            value={apiKey}
            onChange={(event) => setApiKey(event.target.value)}
            disabled={saving || !canManage}
          />
        </SettingRow>
      )}
      {canManage && (
        <ActionsRow
          label={t('workspaceServices.search.test')}
          description={t(
            search.provider === 'space'
              ? 'workspaceServices.search.testSpaceHelp'
              : 'workspaceServices.search.testHelp',
          )}
          dirty={dirty}
          canSave={!needsKey}
          saving={saving}
          onSave={save}
          onTest={test}
          testOk={t('workspaceServices.search.testPassed')}
        />
      )}
    </SettingsGroup>
  );
}

function RenderServiceGroup({
  initial,
  canManage,
}: {
  initial: RenderServiceSettings;
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const [saved, setSaved] = useState(initial);
  const [provider, setProvider] = useState<RenderServiceProvider>(
    initial.services.render.provider,
  );
  const [url, setUrl] = useState(initial.services.render.url);
  const [token, setToken] = useState('');
  const [saving, setSaving] = useState(false);

  const render = saved.services.render;
  const trimmedUrl = url.trim().replace(/\/+$/, '');
  // Core drops the saved token when the URL changes.
  const hasSavedToken =
    render.token === SECRET_MASK && trimmedUrl === render.url;
  const dirty =
    provider !== render.provider ||
    (provider === 'custom' &&
      (trimmedUrl !== render.url || token.trim() !== ''));
  const canSave = provider !== 'custom' || /^https?:\/\/\S+$/.test(trimmedUrl);

  async function save() {
    setSaving(true);
    try {
      const result = await backendClient.setRenderServiceSettings(
        provider,
        provider === 'custom' ? trimmedUrl : render.url,
        provider === 'custom' && token.trim() ? token.trim() : undefined,
      );
      setSaved(result);
      setProvider(result.services.render.provider);
      setUrl(result.services.render.url);
      setToken('');
      toast.success(t('workspaceServices.saved'));
    } catch (error) {
      const key = renderErrorKey(error);
      toast.error(
        key ? t(key) : errorText(error, t('workspaceServices.saveFailed')),
      );
    } finally {
      setSaving(false);
    }
  }

  async function test() {
    try {
      await backendClient.testRenderService();
      toast.success(t('workspaceServices.render.testPassed'));
      return true;
    } catch (error) {
      const key = renderErrorKey(error);
      toast.error(
        key
          ? t(key)
          : errorText(error, t('workspaceServices.render.testFailed')),
      );
      return false;
    }
  }

  const helpKey = {
    [AUTO]: 'workspaceServices.render.autoHelp',
    space: 'workspaceServices.render.spaceHelp',
    custom: 'workspaceServices.render.customHelp',
    off: 'workspaceServices.render.offHelp',
  }[provider ?? AUTO];

  return (
    <SettingsGroup
      data-testid="workspace-services-render"
      title={t('workspaceServices.render.title')}
      hint={t('workspaceServices.render.description')}
    >
      <SettingRow
        labelId="workspace-render-provider-label"
        label={t('workspaceServices.render.provider')}
        description={t(helpKey)}
      >
        <Select
          value={provider ?? AUTO}
          onValueChange={(value) =>
            setProvider(
              value === AUTO ? null : (value as RenderServiceProvider),
            )
          }
          disabled={saving || !canManage}
        >
          <SelectTrigger
            className="w-full sm:w-48"
            aria-labelledby="workspace-render-provider-label"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={AUTO}>
              {t('workspaceServices.render.auto')}
            </SelectItem>
            <SelectItem value="space">
              {t('workspaceServices.render.space')}
            </SelectItem>
            <SelectItem value="custom">
              {t('workspaceServices.render.custom')}
            </SelectItem>
            <SelectItem value="off">
              {t('workspaceServices.render.off')}
            </SelectItem>
          </SelectContent>
        </Select>
      </SettingRow>
      {provider === 'custom' && (
        <>
          <SettingRow
            labelId="workspace-render-url-label"
            label={t('workspaceServices.render.url')}
            description={t('workspaceServices.render.urlHelp')}
          >
            <Input
              className="w-full sm:w-64"
              aria-labelledby="workspace-render-url-label"
              placeholder="http://langbot_renderer:8080"
              value={url}
              onChange={(event) => setUrl(event.target.value)}
              disabled={saving || !canManage}
            />
          </SettingRow>
          <SettingRow
            labelId="workspace-render-token-label"
            label={t('workspaceServices.render.token')}
            description={t(
              hasSavedToken
                ? 'workspaceServices.render.tokenSaved'
                : 'workspaceServices.render.tokenHelp',
            )}
          >
            <Input
              type="password"
              autoComplete="off"
              className="w-full sm:w-64"
              aria-labelledby="workspace-render-token-label"
              placeholder={
                hasSavedToken
                  ? t('workspaceServices.search.apiKeyKeep')
                  : t('workspaceServices.render.tokenOptional')
              }
              value={token}
              onChange={(event) => setToken(event.target.value)}
              disabled={saving || !canManage}
            />
          </SettingRow>
        </>
      )}
      {canManage && (
        <ActionsRow
          label={t('workspaceServices.render.test')}
          description={t(
            render.provider === 'custom'
              ? 'workspaceServices.render.testCustomHelp'
              : render.provider === 'off'
                ? 'workspaceServices.render.testOffHelp'
                : 'workspaceServices.render.testSpaceHelp',
          )}
          dirty={dirty}
          canSave={canSave}
          saving={saving}
          onSave={save}
          onTest={test}
          testOk={t('workspaceServices.render.testPassed')}
        />
      )}
    </SettingsGroup>
  );
}

/** External services the Workspace calls on its members' behalf. */
export default function ServicesPanel({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const canManage = (useCurrentWorkspace()?.permissions ?? []).includes(
    'workspace.update',
  );
  const [search, setSearch] = useState<SearchServiceSettings | null>(null);
  const [render, setRender] = useState<RenderServiceSettings | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!active) return;
    let current = true;
    setFailed(false);
    Promise.all([
      backendClient.getSearchServiceSettings(),
      backendClient.getRenderServiceSettings(),
    ])
      .then(([searchSettings, renderSettings]) => {
        if (!current) return;
        if (
          !searchSettings?.services?.search ||
          !renderSettings?.services?.render
        ) {
          setFailed(true);
          return;
        }
        setSearch(searchSettings);
        setRender(renderSettings);
      })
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
  if (!search || !render) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );
  }
  return (
    <PanelBody className="space-y-6">
      <SearchServiceGroup initial={search} canManage={canManage} />
      <RenderServiceGroup initial={render} canManage={canManage} />
    </PanelBody>
  );
}
