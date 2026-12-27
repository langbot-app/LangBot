import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { loadLocale, locales } from './load-ts.mjs';

const form = readFileSync(
  new URL(
    '../../src/app/home/agents/components/AgentFormComponent.tsx',
    import.meta.url,
  ),
  'utf8',
);

test('a Runner may have a selector entry without a configuration stage', () => {
  assert.equal(form.match(/agents\.noRunnerMetadata/g)?.length, 1);
  assert.match(
    form,
    /!runnerSelectorStage && \([\s\S]*?agents\.noRunnerMetadata/,
  );
  assert.doesNotMatch(form, /!activeRunnerStage &&\s*runnerConfigSchema/);
  assert.match(
    form,
    /if \(!currentRunner \|\| !selectedRunnerOption\)[\s\S]*?agents\.selectedRunnerUnavailable/,
  );
  assert.match(
    form,
    /if \(loadFailed\)\s*return \(\s*<EntityLoadState error onRetry/,
  );
});

test('each Agent concurrency hint explains the limit, queue and zero setting', () => {
  const queues = [
    'queue',
    '排队',
    '排隊',
    '順番待ち',
    'cola',
    'очеред',
    'คิว',
    'hàng đợi',
    'fila',
    '대기열',
  ];
  for (const locale of locales) {
    const hint = loadLocale(locale).agents.concurrencyHint;
    assert.match(hint, /1[–～~]64/, locale);
    assert.match(hint, /0/, locale);
    assert.ok(
      queues.some((word) => hint.includes(word)),
      locale,
    );
    assert.doesNotMatch(hint, /\bCore\b/i, locale);
  }
});
