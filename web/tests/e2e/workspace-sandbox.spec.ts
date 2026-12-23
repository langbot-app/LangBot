import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const settingsUrl = '/home?action=showExecutionEnvironmentSettings';

/** The whole choice row of a backend: its radio plus the label text. */
function option(page: Page, name: RegExp) {
  return page
    .locator('label')
    .filter({ has: page.getByRole('radio', { name }) });
}
const sandboxUrl = '**/api/v1/workspaces/current/sandbox**';

async function installWorkspace(
  page: Page,
  source: 'local' | 'cloud_projection' = 'local',
  viewer = false,
) {
  const workspace = makeWorkspaceEntry(
    'sandbox-workspace',
    'Sandbox Workspace',
    source,
  );
  workspace.permissions = viewer
    ? ['workspace.view']
    : ['workspace.view', 'workspace.update'];
  workspace.membership.role = viewer ? 'viewer' : 'owner';
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
  });
}

async function setup(
  page: Page,
  mode: 'owner' | 'viewer' | 'unavailable' | 'cloud' = 'owner',
) {
  await installWorkspace(
    page,
    mode === 'cloud' ? 'cloud_projection' : 'local',
    mode === 'viewer',
  );
  if (mode === 'cloud') {
    await page.route('**/api/v1/system/info', (route) =>
      route.fulfill({
        json: {
          code: 0,
          msg: 'ok',
          data: {
            debug: false,
            version: 'frontend-smoke',
            edition: 'community',
            deployment_mode: 'cloud',
            cloud_service_url: 'https://space.langbot.app',
            enable_marketplace: true,
            allow_modify_login_info: true,
            disable_models_service: false,
            limitation: { max_bots: -1, max_pipelines: -1, max_extensions: -1 },
            outbound_ips: [],
            wizard_status: 'completed',
            wizard_progress: null,
          },
        },
      }),
    );
  }
  let backend =
    mode === 'viewer'
      ? 'e2b'
      : mode === 'unavailable'
        ? 'nsjail'
        : mode === 'cloud'
          ? 'opensandbox'
          : 'docker';
  let source = 'workspace';
  let config = {
    api_url: 'http://e2b-api.test:3000',
    sandbox_url: 'http://e2b-proxy.test:3001',
    template: 'base',
  };
  let e2bAvailable = mode !== 'unavailable' && mode !== 'cloud';
  let reason: string | null = e2bAvailable ? null : 'missing_credentials';
  const writes: unknown[] = [];
  const checks: unknown[] = [];
  const runs: unknown[] = [];
  let limits: Record<string, number> = {};
  const common = { timeout_sec: true, idle_ttl_sec: true, max_sessions: true };
  const local = {
    ...common,
    cpus: true,
    memory_mb: true,
    pids_limit: true,
    workspace_quota_mb: true,
  };
  await page.route(sandboxUrl, async (route) => {
    const request = route.request();
    if (request.method() === 'POST') {
      const body = request.postDataJSON();
      (request.url().endsWith('/test') ? runs : checks).push(body);
      e2bAvailable = body.e2b?.api_key !== 'invalid';
      reason = e2bAvailable ? null : 'authentication_failed';
    }
    if (request.method() === 'PUT') {
      expect(request.headers()['x-workspace-id']).toBe('sandbox-workspace');
      const body = request.postDataJSON();
      writes.push(body);
      if (body.e2b_source) source = body.e2b_source;
      backend = body.backend;
      limits = body.limits || limits;
      if (body.e2b)
        config = {
          api_url: body.e2b.api_url,
          sandbox_url: body.e2b.sandbox_url,
          template: body.e2b.template,
        };
    }
    await route.fulfill({
      json: {
        code: 0,
        msg: 'ok',
        data: {
          backend,
          effective_backend: backend,
          enabled: true,
          e2b_configurable: true,
          limits,
          limit_defaults: {
            timeout_sec: 30,
            idle_ttl_sec: 300,
            max_sessions: 64,
            cpus: 1,
            memory_mb: 512,
            pids_limit: 128,
            workspace_quota_mb: null,
          },
          limit_caps: {
            timeout_sec: 120,
            idle_ttl_sec: 86400,
            max_sessions: 64,
            cpus: 8,
            memory_mb: 8192,
            pids_limit: 1024,
            workspace_quota_mb: 10240,
          },
          e2b: {
            ...config,
            api_key_configured:
              (mode !== 'unavailable' && mode !== 'cloud') ||
              writes.some((write) => (write as { e2b?: unknown }).e2b),
            source,
          },
          platform_sandbox:
            mode === 'cloud'
              ? {
                  backend: 'opensandbox',
                  enabled: true,
                  ready: true,
                  revision: 6,
                  default_template: 'python',
                  min_cpus: 0.5,
                  max_cpus: 0.5,
                  default_cpus: 0.5,
                  memory_mb_per_vcpu: 1027,
                  credits_per_vcpu_second: 10,
                  credits_per_gib_second: 5,
                  min_charge_seconds: 10,
                  min_balance_credits: 5001,
                }
              : undefined,
          backends: [
            {
              name: 'docker',
              limit_capabilities: local,
              available: mode !== 'unavailable' && mode !== 'cloud',
              reason:
                mode === 'unavailable'
                  ? 'docker_unreachable'
                  : mode === 'cloud'
                    ? 'policy_restricted'
                    : null,
            },
            {
              name: 'e2b',
              limit_capabilities: common,
              managed_processes: false,
              template_validation: 'unsupported',
              available: e2bAvailable,
              reason,
              template_validated:
                request.url().endsWith('/test') && e2bAvailable,
            },
            {
              name: 'nsjail',
              limit_capabilities: local,
              available: mode === 'unavailable',
              reason: mode === 'unavailable' ? null : 'policy_restricted',
            },
            ...(mode === 'cloud'
              ? [
                  {
                    name: 'opensandbox',
                    limit_capabilities: { timeout_sec: true },
                    managed_processes: false,
                    available: true,
                    reason: null,
                  },
                ]
              : []),
          ],
        },
      },
    });
  });
  await page.goto(settingsUrl);
  return { writes, checks, runs, backend: () => backend };
}

const disabled = {
  enabled: false,
  backend: null,
  effective_backend: null,
  backends: [],
};

test('disabled Box and an empty detection result have distinct guidance and recover on refresh', async ({
  page,
}) => {
  await installWorkspace(page);
  await page.route(sandboxUrl, async (route) => {
    const request = route.request();
    expect(request.method()).toBe('GET');
    const enabled =
      new URL(request.url()).searchParams.get('refresh') === 'true';
    await route.fulfill({ json: { code: 0, data: { ...disabled, enabled } } });
  });
  await page.goto(settingsUrl);
  const panel = page.getByRole('dialog');
  const refresh = panel.getByRole('button', { name: 'Check again' });
  await expect(panel.getByRole('status')).toContainText('Box is disabled');
  await expect(panel.getByRole('status')).toContainText('box.enabled');
  await expect(panel.getByRole('radio')).toHaveCount(0);
  await refresh.click();
  await expect(panel.getByRole('status')).toContainText(
    'No execution environments detected',
  );
  await expect(panel.getByRole('status')).toContainText('Box Runtime');
  await expect(panel.getByRole('status')).not.toContainText('box.enabled');
  await expect(panel.getByRole('radio')).toHaveCount(0);
  await page.unroute(sandboxUrl);
  await refresh.click();
  await expect(panel.getByRole('radio', { name: /Docker/ })).toBeChecked();
  // The default Docker fixture exposes no editable limits, so none are shown.
  await expect(
    panel.getByText('Workspace limits', { exact: true }),
  ).toHaveCount(0);
  await expect(
    panel.getByText('No execution environments detected'),
  ).toHaveCount(0);
});

test('a failed initial load retries workspace permissions and sandbox settings', async ({
  page,
}) => {
  await installWorkspace(page);
  await page.route(sandboxUrl, (route) =>
    route.fulfill({ status: 503, json: { code: 503, msg: 'Unavailable' } }),
  );
  await page.goto(settingsUrl);
  const panel = page.getByRole('dialog');
  await expect(panel.getByRole('alert')).toContainText(
    'Failed to check environments',
  );
  await expect(panel.getByText('Box is disabled')).toHaveCount(0);
  await page.unroute(sandboxUrl);
  await panel.getByRole('button', { name: 'Check again' }).click();
  await expect(panel.getByRole('radio', { name: /Docker/ })).toBeEnabled();
  await expect(panel.getByRole('alert')).toHaveCount(0);
});

test('unavailable backends without a saved selection retain their reasons across a failed refresh', async ({
  page,
}) => {
  await installWorkspace(page);
  await page.route(sandboxUrl, (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          ...disabled,
          enabled: true,
          backends: [
            { name: 'docker', available: false, reason: 'docker_unreachable' },
          ],
        },
      },
    }),
  );
  await page.goto(settingsUrl);
  const panel = page.getByRole('dialog');
  const docker = option(page, /Docker/);
  await expect(panel.getByRole('status')).toContainText(
    'No available environment',
  );
  await expect(docker).toContainText(
    'Docker daemon is stopped or access is denied',
  );
  await page.route(sandboxUrl, (route) => route.abort(), { times: 1 });
  const refresh = panel.getByRole('button', { name: 'Check again' });
  await refresh.click();
  await expect(panel.getByRole('alert')).toContainText(
    'Failed to check environments',
  );
  await expect(docker).toBeVisible();
  await refresh.click();
  await expect(panel.getByRole('alert')).toHaveCount(0);
  await expect(docker).toContainText(
    'Docker daemon is stopped or access is denied',
  );
});

test('cloud workspaces keep policy and credential reasons without local setup instructions', async ({
  page,
}) => {
  await installWorkspace(page, 'cloud_projection');
  await page.route(sandboxUrl, (route) => {
    const enabled =
      new URL(route.request().url()).searchParams.get('refresh') === 'true';
    return route.fulfill({
      json: {
        code: 0,
        data: {
          enabled,
          backend: 'e2b',
          effective_backend: 'e2b',
          backends: enabled
            ? [
                {
                  name: 'docker',
                  available: false,
                  reason: 'policy_restricted',
                },
                {
                  name: 'e2b',
                  available: false,
                  reason: 'missing_credentials',
                },
              ]
            : [],
        },
      },
    });
  });
  await page.goto(settingsUrl);
  const panel = page.getByRole('dialog');
  await expect(panel.getByRole('status')).toContainText('Box is disabled');
  await expect(panel).not.toContainText('box.enabled');
  await expect(
    panel.getByRole('button', { name: 'Test connection' }),
  ).toHaveCount(0);
  await panel.getByRole('button', { name: 'Check again' }).click();
  // Backends the platform policy forbids are not offered at all.
  await expect(panel.getByRole('radio', { name: /Docker/ })).toHaveCount(0);
  await expect(panel).not.toContainText('Restricted by platform policy');
  await expect(option(page, /E2B/)).toContainText('E2B API key is missing');
  await expect(panel.getByLabel('API Key', { exact: true })).toBeEnabled();
  await expect(panel).not.toContainText('No execution environments detected');
});

test('cloud offers the platform sandbox and the workspace E2B account, hiding restricted backends and locked limits', async ({
  page,
}) => {
  const state = await setup(page, 'cloud');
  const platform = page.getByRole('radio', { name: /OpenSandbox/ });
  const e2b = page.getByRole('radio', { name: /E2B/ });
  await expect(platform).toHaveAttribute('aria-checked', 'true');
  await expect(option(page, /OpenSandbox/)).toContainText('Active');
  await expect(page.getByRole('radio')).toHaveCount(2);
  await expect(page.getByRole('radio', { name: /Docker/ })).toHaveCount(0);
  await expect(page.getByRole('radio', { name: /nsjail/ })).toHaveCount(0);
  // 0.5 vCPU at 1027 MiB/vCPU rounds to 514 MiB before pricing.
  await expect(page.getByText(/5\.41 credits\/hr/)).toBeVisible();
  await expect(page.getByText(/Minimum balance 1\.0002 credits/)).toBeVisible();

  // Only the fields this backend lets the Workspace change are shown.
  await page.getByRole('button', { name: 'Customize', exact: true }).click();
  await expect(
    page.getByLabel('Command timeout (seconds)', { exact: true }),
  ).toBeEnabled();
  await expect(page.getByLabel('CPU cores', { exact: true })).toHaveCount(0);
  await expect(
    page.getByLabel('Maximum sandboxes', { exact: true }),
  ).toHaveCount(0);

  await e2b.click();
  await expect(page.getByText(/credits\/hr/)).toHaveCount(0);
  await expect(
    page.getByText('Your E2B account', { exact: true }),
  ).toBeVisible();
  const saveAndSwitch = page.getByRole('button', {
    name: 'Save & switch to E2B',
    exact: true,
  });
  await expect(saveAndSwitch).toBeDisabled();
  await page.getByLabel('API Key', { exact: true }).fill('byo-key');
  await saveAndSwitch.click();
  await expect(option(page, /E2B/)).toContainText('Active');
  expect(state.checks.at(-1)).toMatchObject({ e2b_source: 'workspace' });
  expect(state.writes).toHaveLength(1);
  expect(state.writes[0]).toMatchObject({
    backend: 'e2b',
    e2b_source: 'workspace',
    e2b: { api_key: 'byo-key' },
  });
  await expect(page.getByLabel('API Key', { exact: true })).toHaveValue('');
  expect(state.runs).toHaveLength(0);
});

test('selection and E2B drafts require explicit confirmation; failed checks do not save', async ({
  page,
}) => {
  const state = await setup(page);
  const dockerCard = page.getByRole('radio', { name: /Docker/ });
  const e2bCard = page.getByRole('radio', { name: /E2B/ });
  await expect(dockerCard).toHaveAttribute('aria-checked', 'true');
  await e2bCard.click();
  await expect(page.getByLabel('API URL', { exact: true })).toHaveValue(
    'http://e2b-api.test:3000',
  );
  await expect(page.getByLabel('API Key', { exact: true })).toHaveValue('');
  expect(state.writes).toHaveLength(0);
  expect(state.backend()).toBe('docker');
  await page.getByLabel('Template', { exact: true }).fill('python');
  const saveAndSwitch = page.getByRole('button', {
    name: 'Save & switch to E2B',
    exact: true,
  });
  await expect(saveAndSwitch).toBeEnabled();
  await saveAndSwitch.click();
  await expect(
    page.getByText('Saved; applies to new tasks', { exact: true }),
  ).toBeVisible();
  expect(state.writes).toHaveLength(1);
  expect(state.backend()).toBe('e2b');
  expect(state.runs).toHaveLength(0);
  await page
    .getByRole('button', { name: 'Test connection', exact: true })
    .click();
  await expect(
    page.getByText(
      'Template verified: temporary sandbox created, executed and deleted',
      { exact: true },
    ),
  ).toBeVisible();
  expect(state.runs).toHaveLength(1);
  expect(state.writes).toHaveLength(1);
  await page.reload();
  await page.goto('/home?action=showExecutionEnvironmentSettings');
  await expect(e2bCard).toHaveAttribute('aria-checked', 'true');
  await expect(page.getByLabel('Template', { exact: true })).toHaveValue(
    'python',
  );
  await expect(page.getByLabel('API Key', { exact: true })).toHaveValue('');
  await page.getByLabel('API Key', { exact: true }).fill('invalid');
  await page
    .getByRole('button', { name: 'Test connection', exact: true })
    .click();
  await expect(
    page
      .getByRole('status')
      .filter({ hasText: 'E2B authentication failed; check API key' }),
  ).toBeVisible();
  const saveChanges = page.getByRole('button', {
    name: 'Save changes',
    exact: true,
  });
  await expect(saveChanges).toBeDisabled();
  expect(state.writes).toHaveLength(1);
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.getByLabel('API Key', { exact: true })).toHaveValue('');
  expect(state.writes).toHaveLength(1);
});

test('unavailable choices show reasons and E2B can be configured directly before saving', async ({
  page,
}) => {
  const state = await setup(page, 'unavailable');
  const nsjailCard = page.getByRole('radio', { name: /nsjail/ });
  const e2bCard = page.getByRole('radio', { name: /E2B/ });
  await expect(nsjailCard).toHaveAttribute('aria-checked', 'true');
  await expect(option(page, /Docker/)).toContainText(
    'Docker daemon is stopped or access is denied',
  );
  await expect(option(page, /E2B/)).toContainText('E2B API key is missing');
  await e2bCard.click();
  const saveAndSwitch = page.getByRole('button', {
    name: 'Save & switch to E2B',
    exact: true,
  });
  await expect(saveAndSwitch).toBeDisabled();
  await page.getByLabel('API Key', { exact: true }).fill('valid-test-key');
  await expect(saveAndSwitch).toBeEnabled();
  expect(state.backend()).toBe('nsjail');
  expect(state.writes).toHaveLength(0);
  await saveAndSwitch.click();
  await expect(
    page.getByRole('button', { name: 'Save changes', exact: true }),
  ).toBeDisabled();
  expect(state.backend()).toBe('e2b');
});

test('viewer can read configuration without receiving an API key or editing settings', async ({
  page,
}) => {
  const state = await setup(page, 'viewer');
  await expect(page.getByRole('radio', { name: /E2B/ })).toBeDisabled();
  await expect(page.getByLabel('API URL', { exact: true })).toHaveValue(
    'http://e2b-api.test:3000',
  );
  await expect(page.getByLabel('API Key', { exact: true })).toHaveValue('');
  await expect(page.getByLabel('API Key', { exact: true })).toBeDisabled();
  await expect(
    page.getByRole('button', { name: 'Save changes', exact: true }),
  ).toBeDisabled();
  expect(state.writes).toHaveLength(0);
});

test('workspace limits persist, reject out-of-range values and hide unsupported E2B controls', async ({
  page,
}) => {
  const state = await setup(page);
  await page.getByRole('button', { name: 'Customize', exact: true }).click();
  const cpu = page.getByLabel('CPU cores', { exact: true });
  await expect(cpu).toBeEnabled();
  await cpu.fill('99');
  const saveChanges = page.getByRole('button', {
    name: 'Save changes',
    exact: true,
  });
  await expect(saveChanges).toBeDisabled();
  expect(state.writes).toHaveLength(0);

  const saveLimits = async (buttonName: string) => {
    const button = page.getByRole('button', { name: buttonName, exact: true });
    await expect(button).toBeEnabled();
    // The button disables during preflight, before the PUT has been sent.
    const [response] = await Promise.all([
      page.waitForResponse(
        (response) =>
          response.request().method() === 'PUT' &&
          new URL(response.url()).pathname ===
            '/api/v1/workspaces/current/sandbox',
      ),
      button.click(),
    ]);
    expect(response.ok()).toBe(true);
    await expect(
      page.getByText('Saved; applies to new tasks', { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Save changes', exact: true }),
    ).toBeDisabled();
  };

  await cpu.fill('0.5');
  await page.getByLabel('Command timeout (seconds)', { exact: true }).fill('2');
  await page.getByLabel('Idle cleanup (seconds)', { exact: true }).fill('60');
  await page.getByLabel('Maximum sandboxes', { exact: true }).fill('2');
  await saveLimits('Save changes');
  expect(state.writes).toHaveLength(1);
  expect(state.writes[0]).toMatchObject({
    limits: { cpus: 0.5, timeout_sec: 2, idle_ttl_sec: 60, max_sessions: 2 },
  });
  await page.reload();
  await page.goto('/home?action=showExecutionEnvironmentSettings');
  await page.getByRole('button', { name: 'Customize', exact: true }).click();
  await expect(cpu).toHaveValue('0.5');
  await page.getByRole('radio', { name: /E2B/ }).click();
  await expect(cpu).toHaveCount(0);
  await expect(
    page.getByLabel('Sandbox disk quota (MiB)', { exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByLabel('Command timeout (seconds)', { exact: true }),
  ).toBeEnabled();
  await saveLimits('Save & switch to E2B');
  expect(state.writes).toHaveLength(2);
  expect(state.writes[1]).toMatchObject({
    limits: { timeout_sec: 2, idle_ttl_sec: 60, max_sessions: 2 },
  });
  expect(
    (state.writes[1] as { limits: Record<string, number> }).limits.cpus,
  ).toBeUndefined();
  expect(state.runs).toHaveLength(0);
});
