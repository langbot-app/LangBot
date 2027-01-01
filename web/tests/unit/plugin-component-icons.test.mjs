import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import * as icons from 'lucide-react';
import { loadTs } from './load-ts.mjs';

const { pluginComponentIconMap } = loadTs(
  new URL(
    '../../src/app/home/plugins/components/plugin-market/PluginComponentIcons.ts',
    import.meta.url,
  ),
  { 'lucide-react': icons },
);

test('Page components have a renderable icon when kind labels are hidden', () => {
  const icon = renderToStaticMarkup(createElement(pluginComponentIconMap.Page));
  assert.ok(icon);
});
