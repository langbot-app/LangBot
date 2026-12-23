import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import * as jsx from 'react/jsx-runtime';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { loadLocale, loadTs, locales } from './load-ts.mjs';

const controls = new URL(
  '../../src/app/home/components/dynamic-form/',
  import.meta.url,
);
const { default: Preview } = loadTs(
  new URL('InstructionPreview.tsx', controls),
  {
    'react/jsx-runtime': jsx,
    'react-markdown': { default: ReactMarkdown },
    'remark-gfm': { default: remarkGfm },
  },
);

test('instruction preview renders Markdown and tables with no media, links or HTML', () => {
  const html = renderToStaticMarkup(
    jsx.jsx(Preview, {
      value: [
        '# Guidelines',
        '',
        '**Careful** [read this](https://example.org)',
        '',
        '| Task | Role |',
        '|---|---|',
        '| report | editor |',
        '',
        '![image](https://example.org/tracker.png)',
        '[unsafe](javascript:example)',
        '',
        '<img src="https://example.org/external.png">',
        '',
        '<iframe src="https://example.org/"></iframe>',
      ].join('\n'),
    }),
  );
  assert.match(html, /<h1>Guidelines<\/h1>/);
  assert.match(html, /<strong>Careful<\/strong> read this/);
  assert.match(html, /<td>editor<\/td>/);
  assert.doesNotMatch(
    html,
    /<(img|a|iframe|script)\b|href=|src=|example\.org|javascript:/i,
  );
});

test('only declared instruction fields use the Agent editor', () => {
  const form = readFileSync(
    new URL(
      '../../src/app/home/agents/components/AgentFormComponent.tsx',
      import.meta.url,
    ),
    'utf8',
  );
  const control = readFileSync(
    new URL('DynamicFormItemComponent.tsx', controls),
    'utf8',
  );
  assert.match(
    form,
    /field.name === 'session-prompt' && field.type === 'text'/,
  );
  assert.match(form, /fields.filter\(\(item\) => item !== sessionPrompt\)/);
  assert.match(form, /runnerGroups.prompt.length > 0 &&/);
  assert.match(control, /index === 0 && systemContext\?\.edit_instructions/);
  assert.match(control, /\.\.\.promptItems\.slice\(1\)/);
  assert.match(control, /if \(!isSimplePrompt\(field.value\)\)/);
});

test('Agent instruction labels are localized', () => {
  for (const locale of locales) {
    const { agents } = loadLocale(locale);
    for (const key of [
      'instructionsTitle',
      'instructionsPreview',
      'instructionsPlaceholder',
      'instructionsEmpty',
    ]) {
      assert.ok(agents[key]?.trim(), locale + ' ' + key);
    }
  }
});
