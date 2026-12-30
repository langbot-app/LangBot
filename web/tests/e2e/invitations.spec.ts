import { expect, test } from '@playwright/test';

import { installLangBotApiMocks } from './fixtures/langbot-api';

test('terminal invitation errors refresh on a new fragment and allow account switching', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    storage: {
      token: 'playwright-token',
      userEmail: 'another-account@example.com',
    },
  });
  await page.route('**/api/v1/invitations/inspect', async (route) => {
    const body = JSON.parse(route.request().postData() || '{}') as {
      token?: string;
    };
    const code =
      body.token === 'revoked-invitation'
        ? 'invitation_revoked'
        : 'invitation_used';
    await route.fulfill({
      status: 410,
      contentType: 'application/json',
      body: JSON.stringify({ code, msg: code }),
    });
  });

  await page.goto('/invitations/accept#token=used-invitation');
  await expect(page.getByTestId('invitation-error')).toContainText(
    'This invitation was already used.',
  );
  await expect
    .poll(() =>
      page.evaluate(() =>
        sessionStorage.getItem('langbot_pending_invitation_token'),
      ),
    )
    .toBeNull();

  await page.evaluate(() => {
    window.location.hash = 'token=revoked-invitation';
  });
  await expect(page.getByTestId('invitation-error')).toContainText(
    'This invitation was revoked.',
  );

  await page.getByRole('button', { name: 'Back to sign in' }).click();
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByText('Login', { exact: true })).toBeVisible();
  expect(
    await page.evaluate(() => ({
      token: localStorage.getItem('token'),
      userEmail: localStorage.getItem('userEmail'),
    })),
  ).toEqual({ token: null, userEmail: null });
});

test('login preserves an explicit invitation email mismatch error', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: false });
  await page.route('**/api/v1/invitations/inspect', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          invitation: {
            masked_email: 'i***@example.com',
            role: 'viewer',
            status: 'pending',
            expires_at: '2099-01-01T00:00:00',
          },
          workspace: {
            name: 'Playwright Workspace',
            slug: 'playwright-workspace',
          },
        },
        msg: 'ok',
      }),
    });
  });
  await page.route('**/api/v1/invitations/accept', async (route) => {
    await route.fulfill({
      status: 400,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 'invitation_email_mismatch',
        msg: 'Invitation email does not match the Account',
      }),
    });
  });

  await page.goto('/invitations/accept#token=mismatch-invitation');
  await page.goto('/login?invitation=1');
  await page.getByPlaceholder('Enter email address').fill('other@example.com');
  await page.getByPlaceholder('Enter password').fill('password');
  await page.getByRole('button', { name: 'Login with password' }).click();

  await expect(page).toHaveURL(
    /\/invitations\/accept\?error=invitation_email_mismatch$/,
  );
  // The same copy is also shown as a transient toast, so target the page's
  // inline error region to keep the assertion deterministic.
  await expect(page.getByTestId('invitation-error')).toContainText(
    'This invitation belongs to a different email address.',
  );
  await expect(page.getByText('Login successful')).toHaveCount(0);
});

test('an OAuth-only OSS instance registers the invited email with a local password', async ({
  page,
}) => {
  let registration: { email?: string; password?: string } | undefined;
  await installLangBotApiMocks(page, { authenticated: false });
  await page.route('**/api/v1/user/account-info', async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 800));
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          initialized: true,
          authenticated_invitation_acceptance_enabled: false,
          invitation_registration_enabled: true,
          password_login_enabled: false,
          space_login_enabled: true,
        },
        msg: 'ok',
      }),
    });
  });
  await page.route('**/api/v1/invitations/inspect', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          invitation: {
            masked_email: 'i***@example.com',
            role: 'viewer',
            status: 'pending',
            expires_at: '2099-01-01T00:00:00',
          },
          workspace: {
            name: 'Playwright Workspace',
            slug: 'playwright-workspace',
          },
        },
        msg: 'ok',
      }),
    });
  });
  await page.route('**/api/v1/invitations/accept', async (route) => {
    const body = JSON.parse(route.request().postData() || '{}') as {
      registration?: { email?: string; password?: string };
    };
    registration = body.registration;
    if (body.registration?.email !== 'invited@example.com') {
      await route.fulfill({
        status: 403,
        contentType: 'application/json',
        body: JSON.stringify({
          code: 'invitation_email_mismatch',
          msg: 'Invitation email does not match the Account',
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          login_required: true,
          workspace_uuid: 'workspace-playwright',
        },
        msg: 'ok',
      }),
    });
  });

  await page.goto('/invitations/accept#token=oss-local-registration');

  await expect(page.getByText('Playwright Workspace')).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Login with LangBot Account' }),
  ).toHaveCount(0);
  await expect(page.locator('#invite-email')).toHaveValue('');
  await expect(page.getByTestId('invitation-email-hint')).toContainText(
    'i***@example.com',
  );
  await expect(page.getByText('invited@example.com')).toHaveCount(0);
  await expect(page.locator('#invite-password')).toBeVisible();
  await expect(page.locator('#invite-password-confirm')).toBeVisible();
  for (const inputId of ['invite-password', 'invite-password-confirm']) {
    const input = page.locator(`#${inputId}`);
    const field = input.locator('xpath=..');
    await expect(field).toHaveClass(/relative/);
    await expect(field.locator('svg')).toBeVisible();
    await expect(input).toHaveClass(/pl-10/);
  }
  await expect(
    page.getByRole('button', { name: 'Create account and accept' }),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'I already have an account' }),
  ).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Login with LangBot Account' }),
  ).toHaveCount(0);

  await page.locator('#invite-password').fill('invite-password-123');
  await page.locator('#invite-password-confirm').fill('invite-password-123');

  // A mistyped address is reported but the form stays usable.
  await page.locator('#invite-email').fill('typo@example.com');
  await page.getByRole('button', { name: 'Create account and accept' }).click();
  await expect(page.getByTestId('invitation-error')).toContainText(
    'different email address',
  );
  await expect(page.locator('#invite-email')).toBeVisible();
  await expect(page).toHaveURL(/\/invitations\/accept/);

  await page.locator('#invite-email').fill(' invited@example.com ');
  await page.getByRole('button', { name: 'Create account and accept' }).click();

  await expect(page).toHaveURL(/\/login\?invitation=1$/);
  expect(registration).toEqual({
    email: 'invited@example.com',
    password: 'invite-password-123',
  });
  expect(await page.evaluate(() => localStorage.getItem('token'))).toBeNull();
});

test('an authenticated OSS invitation requires logout before registration', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    storage: {
      token: 'playwright-token',
      userEmail: 'invited@example.com',
    },
  });
  await page.route('**/api/v1/invitations/inspect', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          invitation: {
            masked_email: 'i***@example.com',
            role: 'viewer',
            status: 'pending',
            expires_at: '2099-01-01T00:00:00',
          },
          workspace: {
            name: 'Playwright Workspace',
            slug: 'playwright-workspace',
          },
        },
        msg: 'ok',
      }),
    });
  });

  await page.goto('/invitations/accept#token=logout-invitation');
  await expect(
    page.getByText(
      'Sign out first, then sign in with the invited account. Your invitation will be preserved.',
    ),
  ).toBeVisible();
  await page
    .getByRole('button', {
      name: 'Sign out and return to this invitation',
    })
    .click();

  await expect(page).toHaveURL(/\/login\?invitation=1$/);
  expect(
    await page.evaluate(() => ({
      token: localStorage.getItem('token'),
      userEmail: localStorage.getItem('userEmail'),
      invitation: sessionStorage.getItem('langbot_pending_invitation_token'),
    })),
  ).toEqual({
    token: null,
    userEmail: null,
    invitation: 'logout-invitation',
  });
});

test('an authenticated Cloud Account can accept its invitation directly', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    storage: {
      token: 'invited-account-token',
      userEmail: 'invited@example.com',
    },
  });
  await page.route('**/api/v1/user/account-info', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          initialized: true,
          authenticated_invitation_acceptance_enabled: true,
          invitation_registration_enabled: false,
          password_login_enabled: false,
          space_login_enabled: true,
        },
        msg: 'ok',
      }),
    });
  });
  await page.route('**/api/v1/invitations/inspect', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          invitation: {
            masked_email: 'i***@example.com',
            role: 'viewer',
            status: 'pending',
            expires_at: '2099-01-01T00:00:00',
          },
          workspace: {
            name: 'Playwright Workspace',
            slug: 'playwright-workspace',
          },
        },
        msg: 'ok',
      }),
    });
  });

  let acceptanceAuthorization = '';
  await page.route('**/api/v1/invitations/accept', async (route) => {
    acceptanceAuthorization = route.request().headers().authorization ?? '';
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          token: 'accepted-cloud-account-token',
          workspace_uuid: 'workspace-playwright',
        },
        msg: 'ok',
      }),
    });
  });

  await page.goto('/invitations/accept#token=cloud-invitation');

  await expect(
    page.getByRole('button', { name: 'Accept Invitation' }),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Accept Invitation' }).click();
  await expect(page).toHaveURL(/\/home\/bots$/);
  expect(acceptanceAuthorization).toBe('Bearer invited-account-token');
});

test('Space OAuth accepts a pending invitation with the freshly authenticated account', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: false,
    storage: {
      token: 'stale-other-account-token',
      userEmail: 'other@example.com',
    },
  });
  await page.addInitScript(() => {
    sessionStorage.setItem(
      'langbot_pending_invitation_token',
      'matching-invitation',
    );
  });

  await page.route('**/api/v1/user/space/callback', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          token: 'fresh-invited-account-token',
          user: 'invited@example.com',
        },
        msg: 'ok',
      }),
    });
  });
  await page.route('**/api/v1/user/info', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          account_uuid: 'invited-account',
          user: 'invited@example.com',
          account_type: 'space',
          has_password: false,
        },
        msg: 'ok',
      }),
    });
  });

  let acceptanceAuthorization = '';
  let acceptanceBody: unknown;
  await page.route('**/api/v1/invitations/accept', async (route) => {
    acceptanceAuthorization = route.request().headers().authorization ?? '';
    acceptanceBody = route.request().postDataJSON();
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        code: 0,
        data: {
          token: 'accepted-invited-account-token',
          workspace_uuid: 'workspace-playwright',
        },
        msg: 'ok',
      }),
    });
  });

  await page.goto('/auth/space/callback?code=oauth-code&state=oauth-state');

  await expect(page).toHaveURL(/\/home\/bots$/, {
    timeout: 5_000,
  });
  expect(acceptanceAuthorization).toBe('Bearer fresh-invited-account-token');
  expect(acceptanceBody).toEqual({ token: 'matching-invitation' });
  expect(
    await page.evaluate(() => ({
      token: localStorage.getItem('token'),
      userEmail: localStorage.getItem('userEmail'),
      invitation: sessionStorage.getItem('langbot_pending_invitation_token'),
    })),
  ).toEqual({
    token: 'accepted-invited-account-token',
    userEmail: 'invited@example.com',
    invitation: null,
  });
});

test('a missing invitation never leaves a checking message above the error', async ({
  page,
}) => {
  await installLangBotApiMocks(page);
  await page.goto('/invitations/accept');
  await expect(page.getByTestId('invitation-error')).toBeVisible();
  await expect(page.getByText('Checking this invitation...')).toHaveCount(0);
});
