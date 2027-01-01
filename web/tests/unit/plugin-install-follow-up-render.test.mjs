import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import jsxRuntime from 'react/jsx-runtime';
import { renderToStaticMarkup } from 'react-dom/server';
import * as router from 'react-router-dom';
import * as icons from 'lucide-react';
import * as clsx from 'clsx';
import * as tailwindMerge from 'tailwind-merge';
import { loadTs } from './load-ts.mjs';

const { default: FollowUp } = loadTs(
  new URL(
    '../../src/app/home/plugins/components/plugin-install-task/PluginInstallFollowUp.tsx',
    import.meta.url,
  ),
  {
    'react/jsx-runtime': jsxRuntime,
    'react-router-dom': router,
    'react-i18next': { useTranslation: () => ({ t: (key) => key }) },
    'lucide-react': icons,
    '@/lib/utils': loadTs(new URL('../../src/lib/utils.ts', import.meta.url), {
      clsx,
      'tailwind-merge': tailwindMerge,
    }),
  },
);

function render(plugin) {
  return renderToStaticMarkup(
    createElement(
      router.MemoryRouter,
      null,
      createElement(FollowUp, { plugin }),
    ),
  );
}

function links(...kinds) {
  const components = kinds.map((kind) => ({
    manifest: { manifest: { kind } },
  }));
  return Array.from(
    render({ components }).matchAll(/href="([^"]+)"/g),
    ([, href]) => href,
  );
}

test('the same next steps appear once in stable order for mixed manifests', () => {
  const kinds = [
    'KnowledgeEngine',
    'Tool',
    'Runner',
    'Command',
    'EventListener',
  ];
  const destinations = [
    '/home/agents?id=new',
    '/home/bots',
    '/home/pipelines?id=new',
    '/home/knowledge?id=new',
  ];
  assert.deepEqual(links(...kinds), destinations);
  assert.deepEqual(links(...kinds.reverse()), destinations);
});

test('each component leads to its own configuration page', () => {
  assert.deepEqual(links('Runner'), ['/home/agents?id=new']);
  assert.deepEqual(links('KnowledgeEngine'), ['/home/knowledge?id=new']);
  assert.deepEqual(links('Command'), ['/home/bots']);
  assert.deepEqual(links('EventListener'), ['/home/bots']);
  assert.deepEqual(links('Tool', 'Page', 'KnowledgeRetriever'), [
    '/home/pipelines?id=new',
  ]);
});

test('page-only and incomplete installs show no follow-up', () => {
  const page = { manifest: { manifest: { kind: 'Page' } } };
  for (const plugin of [null, {}, { components: [page, { manifest: null }] }]) {
    assert.equal(render(plugin), '');
  }
});
