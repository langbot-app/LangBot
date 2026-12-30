import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import ts from 'typescript';
const source = fs.readFileSync(
  new URL('../../src/i18n/supported-language.ts', import.meta.url),
  'utf8',
);
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText;
const module = { exports: {} };
new Function('module', 'exports', compiled)(module, module.exports);
const { toSupportedLanguage, SUPPORTED_LANGUAGES } = module.exports;

test('browser codes map to the bundled locale the UI renders', () => {
  const cases = {
    'zh-CN': 'zh-Hans',
    zh: 'zh-Hans',
    'zh-SG': 'zh-Hans',
    'zh-TW': 'zh-Hant',
    'zh-HK': 'zh-Hant',
    'zh-Hant-TW': 'zh-Hant',
    ja: 'ja-JP',
    'en-GB': 'en-US',
    en: 'en-US',
    'es-MX': 'es-ES',
    'pt-PT': 'pt-BR',
    ko: 'ko-KR',
    'ko-KR': 'ko-KR',
    ru: 'ru-RU',
    th: 'th-TH',
    'vi-VN': 'vi-VN',
    fr: 'en-US',
    '': 'en-US',
  };
  for (const [input, expected] of Object.entries(cases)) {
    assert.equal(toSupportedLanguage(input), expected, input);
  }
});

test('bundled locales map to themselves, case-insensitively', () => {
  for (const lng of SUPPORTED_LANGUAGES) {
    assert.equal(toSupportedLanguage(lng), lng);
    assert.equal(toSupportedLanguage(lng.toLowerCase()), lng);
  }
});
