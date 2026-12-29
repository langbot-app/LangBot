import { test, expect } from './observed';
import { restartCore } from './stack';
import {
  migration,
  current,
  ids,
  prompt,
  status,
  afterDecision,
} from './knowledge-migration';

test('discarding the migration offer leaves the current library intact and creates no imported rows', async ({
  page,
}) => {
  const modal = await prompt(page);
  expect(await ids(page)).toEqual([current]);
  const [reply] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.request().method() === 'POST' &&
        r.url().endsWith(migration + '/dismiss'),
    ),
    modal.getByRole('button', { name: 'Discard Original Data' }).click(),
  ]);
  expect((await reply.json()).code).toBe(0);
  await expect(modal).toHaveCount(0);
  expect((await status(page)).needed).toBe(false);
  expect(await ids(page)).toEqual([current]);
});

test('a dismissed legacy migration stays closed on a bookmarked library after restart', async ({
  page,
}) => {
  await restartCore();
  await afterDecision(page, [current]);
});
