import type { Page } from '@playwright/test';

export async function openRunnerPage(
  page: Page,
  token: string,
  initialPath: string,
) {
  const onboarding = await page.addInitScript(
    ({ token }) => {
      localStorage.setItem('token', token);
      localStorage.setItem('userEmail', 'admin@langbot.test');
      localStorage.setItem('langbot_language', 'en-US');
      for (const key of [
        'langbot_sidebar_guide_v1',
        'langbot_pipeline_setup_guide_v1',
      ]) {
        localStorage.setItem(key, 'completed');
      }
    },
    { token },
  );
  await page.goto(initialPath, {
    waitUntil: 'domcontentloaded',
  });
  return onboarding;
}
