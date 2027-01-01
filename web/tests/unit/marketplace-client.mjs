import axios from 'axios';
import i18next from 'i18next';
import * as react from 'react';
import { loadTs } from './load-ts.mjs';

const infra = new URL('../../src/app/infra/', import.meta.url);
const workspace = loadTs(new URL('http/workspaceContext.ts', infra));
const dependencies = {
  axios: { default: axios },
  i18next: { default: i18next },
  react,
  './workspaceContext': workspace,
  './backendUrl': {}, // Vite-only URL helpers are unused by these JSON requests.
  '@/app/infra/entities/plugin': loadTs(
    new URL('entities/plugin/index.ts', infra),
  ),
  '@/lib/space-link': loadTs(
    new URL('../../src/lib/space-link.ts', import.meta.url),
  ),
};
const { BackendClient } = loadTs(
  new URL('http/BackendClient.ts', infra),
  dependencies,
);
const { CloudServiceClient } = loadTs(
  new URL('http/CloudServiceClient.ts', infra),
  dependencies,
);

// Run both clients and their serializers. Only the HTTP transport is offline.
export function loadMarketplace(t, path, respond) {
  const adapter = async ({ method, url, data }) => {
    const result = await respond(
      `${method.toUpperCase()} ${url}`,
      data && JSON.parse(data),
    );
    return { data: { code: 0, data: result } };
  };
  const create = axios.create;
  t.mock.method(axios, 'create', (options) => create({ ...options, adapter }));
  const cloud = new CloudServiceClient();
  const api = loadTs(new URL('../home/' + path, infra), {
    '@/app/infra/entities/plugin': dependencies['@/app/infra/entities/plugin'],
    '@/app/infra/http/workspaceContext': workspace,
    '@/app/infra/http': {
      backendClient: new BackendClient('/'),
      getCloudServiceClient: async () => cloud,
    },
  });
  return { api, cloud, setWorkspace: workspace.setActiveWorkspaceUuid };
}
