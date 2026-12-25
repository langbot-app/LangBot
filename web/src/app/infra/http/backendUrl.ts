export function resolveBackendBaseUrl(
  configuredBaseUrl: string | undefined,
  origin: string,
): string {
  const normalizedOrigin = origin.replace(/\/+$/, '');
  const configured = configuredBaseUrl?.trim() ?? '';

  if (!configured || configured === '/') {
    return normalizedOrigin;
  }

  if (/^https?:\/\//i.test(configured)) {
    return configured.replace(/\/+$/, '');
  }

  return `${normalizedOrigin}/${configured.replace(/^\/+|\/+$/g, '')}`;
}

export function getBackendBaseUrl(): string {
  return resolveBackendBaseUrl(
    import.meta.env.VITE_API_BASE_URL,
    window.location.origin,
  );
}

// Keep the assistant's connection prompt in sync with API Integration.
export function getIntegrationEndpoints() {
  const origin =
    typeof window === 'undefined'
      ? 'http://localhost:5300'
      : window.location.origin;
  const base = new URL(
    typeof window === 'undefined' ? origin : getBackendBaseUrl(),
  );
  // Omit credentials, query parameters and fragments from copyable URLs.
  return {
    cliEndpoint: base.origin + base.pathname.replace(/\/+$/, ''),
    mcpEndpoint: origin + '/mcp',
  };
}
