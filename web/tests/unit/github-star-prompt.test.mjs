import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

function loadTs(relativePath) {
  const source = readFileSync(new URL(relativePath, import.meta.url), 'utf8');
  const m = { exports: {} };
  new Function(
    'module',
    'exports',
    'require',
    ts.transpileModule(source, {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
      },
    }).outputText,
  )(m, m.exports, () => ({}));
  return m.exports;
}

function loadPrompt() {
  return loadTs(
    '../../src/app/home/components/star-prompt/star-prompt-state.ts',
  );
}

test('a milestone is shown once, including across page reloads', () => {
  const store = new Map([
    ['langbot_github_star_prompt', '{"state":"dismissed"}'],
  ]);
  globalThis.window = {
    localStorage: {
      getItem: (key) => store.get(key) ?? null,
      setItem: (key, value) => store.set(key, value),
    },
  };
  try {
    const first = loadPrompt();
    assert.equal(first.claimStarMilestone(100), undefined);
    assert.equal(first.claimStarMilestone(499), undefined);
    assert.equal(first.claimStarMilestone(500), 500);
    assert.equal(first.claimStarMilestone(500), undefined);
    const next = loadPrompt();
    assert.equal(next.hasPendingMilestones(), true);
    assert.equal(next.claimStarMilestone(999), undefined);
    assert.equal(next.claimStarMilestone(1000), 1000);
    assert.equal(first.hasPendingMilestones(), false);
    assert.equal(loadPrompt().claimStarMilestone(1200), undefined);
  } finally {
    delete globalThis.window;
  }
});

test('a late first visit shows just the highest milestone without storage', () => {
  const { claimStarMilestone, hasPendingMilestones } = loadPrompt();
  assert.equal(claimStarMilestone(1234), 1000);
  assert.equal(claimStarMilestone(1234), undefined);
  assert.equal(claimStarMilestone(510), undefined);
  assert.equal(hasPendingMilestones(), false);
});

test('star counts use the compact format', () => {
  const { formatStarCount } = loadPrompt();
  assert.equal(formatStarCount(987), '987');
  assert.equal(formatStarCount(56321), '56.3k');
});

test('every locale has the prompt copy with the total placeholder', () => {
  for (const locale of [
    'zh-Hans',
    'zh-Hant',
    'en-US',
    'ja-JP',
    'es-ES',
    'ru-RU',
    'pt-BR',
    'ko-KR',
    'th-TH',
    'vi-VN',
  ]) {
    const messages = loadTs(`../../src/i18n/locales/${locale}.ts`).default;
    const copy = messages.githubStarPrompt;
    assert.ok(messages.supportLangBot.moreSupport?.trim(), locale);
    assert.ok(messages.survey.thanks?.trim(), locale);
    assert.ok(copy, locale);
    assert.match(copy.title, /\{\{total\}\}/, locale);
    for (const key of ['description', 'star', 'close']) {
      assert.ok(copy[key]?.trim(), `${locale}.${key}`);
    }
  }
});
