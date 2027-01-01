export const api = '/api/v1/runtimes';

export interface RuntimeBinding {
  uuid: string;
  name: string;
}

export interface RuntimeList {
  can_pair: boolean;
  items: RuntimeMachine[];
}

export interface RuntimeMachine {
  runtime_id: string;
  name: string;
  mine: boolean;
  manageable: boolean;
  status: 'pending' | 'online' | 'offline' | 'revoked' | 'expired';
  agents: RuntimeBinding[];
  pipelines: RuntimeBinding[];
  active_runs: number;
  missing_adapters: string[];
  online: boolean;
  paired: boolean;
  lbctl_version: string;
  detected: string[];
  harnesses: string[];
  last_seen: string | null;
}

export function managementActions(item: RuntimeMachine) {
  const active =
    item.manageable &&
    item.paired &&
    (item.status === 'online' || item.status === 'offline');
  return {
    edit: active && item.mine,
    revoke: active,
    cancel:
      item.manageable &&
      (item.status === 'pending' || item.status === 'expired'),
  };
}

export function statusKey(item: RuntimeMachine) {
  return item.status === 'expired'
    ? 'runtimeMachines.expiredStatus'
    : (`runtimeMachines.${item.status}` as const);
}

export interface Pairing {
  runtime_id: string;
  code: string;
  expires_in: number;
}

export function validName(name: string) {
  const trimmed = name.trim();
  return (
    !!trimmed &&
    [...trimmed].length <= 64 &&
    !/[\p{C}\p{Z}]/u.test(trimmed.replaceAll(' ', '')) &&
    !/\p{Cc}/u.test(name)
  );
}

export function hasBindings(item: RuntimeMachine) {
  return !!(item.agents.length || item.pipelines.length || item.active_runs);
}

export const programs: Record<string, string> = {
  codex: 'Codex',
  'claude-code': 'Claude Code',
  opencode: 'OpenCode',
  gemini: 'Gemini CLI',
  kimi: 'Kimi Code CLI',
  antigravity: 'Antigravity',
};

export function programName(id: string) {
  return Object.hasOwn(programs, id) ? programs[id] : id;
}

export function programList(item: RuntimeMachine) {
  const names = [
    ...new Set([...item.harnesses, ...item.detected, ...item.missing_adapters]),
  ];
  return names.map((id) => ({
    id,
    name: programName(id),
    status: item.harnesses.includes(id)
      ? ('approved' as const)
      : item.missing_adapters.includes(id)
        ? ('adapter' as const)
        : ('unapproved' as const),
  }));
}

// Only emit single shell arguments. URL parsing alone accepts credentials,
// whitespace, and characters that are significant to a command interpreter.
export function pairingEndpoint(raw: string) {
  if (
    !/^https?:\/\/(?:[\w.-]+|\[[a-f0-9:]+\])(?::\d+)?(?:\/[\w./~-]*)?$/i.test(
      raw,
    )
  )
    return null;
  try {
    const url = new URL(raw);
    const loopback =
      url.hostname === 'localhost' ||
      url.hostname === '[::1]' ||
      (url.hostname.startsWith('127.') &&
        /^127(?:\.\d+){3}$/.test(url.hostname));
    if (url.protocol === 'http:' && !loopback) return null;
    if (
      url.port === '0' ||
      raw.split('/').some((segment) => segment === '.' || segment === '..')
    )
      return null;
    return url.origin + url.pathname.replace(/\/+$/, '');
  } catch {
    return null;
  }
}

export function pairingCommand(endpoint: string, code: string) {
  const url = pairingEndpoint(endpoint);
  if (!url || !/^lbp_[A-Za-z0-9_-]{32}$/.test(code)) return null;
  return (
    'lbctl runtime pair --endpoint ' +
    (url.includes('[') ? '"' + url + '"' : url) +
    ' --code ' +
    code
  );
}

export type SetupMethod = 'unix' | 'windows';

export function setupCommand(
  endpoint: string,
  method: SetupMethod,
  headless: boolean,
  foreground: boolean,
) {
  const url = pairingEndpoint(endpoint);
  if (!url) return null;
  const repo =
    'https://raw.githubusercontent.com/langbot-app/langbot-cli/main/';
  const commands = {
    unix: 'curl -fsSL ' + repo + 'install.sh | sh -s -- --setup',
    windows: '& ([scriptblock]::Create((irm ' + repo + 'install.ps1))) --setup',
  };
  return (
    commands[method] +
    ' --endpoint ' +
    (url.includes('[') ? '"' + url + '"' : url) +
    (headless ? ' --no-browser' : '') +
    (foreground ? ' --foreground' : '')
  );
}
