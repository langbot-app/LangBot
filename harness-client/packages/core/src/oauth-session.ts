import type { InspectorExecutionRequest } from './rpc-transport.js';

/** Application-layer requests. The adapter must send these only inside HTS1. */
export interface EncryptedHarnessRpc {
  exchangeSpaceCode?(input: SpaceCodeExchange & { workspace_uuid: string }): Promise<{ status: number; body: unknown }>;
  getExecutionDetail?(input: InspectorExecutionRequest, accessToken: string): Promise<{ status: number; body: unknown }>;
  request(input: {
    method: 'GET' | 'POST';
    path: string;
    headers?: Record<string, string>;
    query?: Record<string, string>;
    auth?: { kind: 'oauth'; token: string };
    body?: Record<string, string>;
  }): Promise<{ status: number; body: unknown }>;
}

type OAuthReply = Awaited<ReturnType<EncryptedHarnessRpc['request']>>;
type SpaceCodeExchange = { code: string; code_verifier: string; redirect_uri: string; account_uuid: string };
type Grant = { access: string; refresh: string; expiresAt: number };
type Handoff = { ticket: string; url: string; expiresAt: number };
const bounded = (value: unknown, max = 8192): value is string =>
  typeof value === 'string' && value.length > 0 && value.length <= max;
const fields = (reply: OAuthReply) => {
  const body = (typeof reply.body === 'object' && reply.body !== null ? reply.body : {}) as Record<string, unknown>;
  return body.code === 0 && typeof body.data === 'object' && body.data !== null
    ? body.data as Record<string, unknown> : body;
};
const tokenPath = '/oauth/token';

/** One enrollment per controller, with exactly one active Workspace grant in memory. */
export class WorkspaceOAuthSession {
  private grant?: Grant;
  private handoff?: Handoff;
  private busy = false;
  private closed = false;
  private refreshing?: Promise<Grant>;
  private readonly origin: string;

  constructor(private readonly rpc: EncryptedHarnessRpc, baseUrl: string, readonly bindingId: string,
    private readonly deviceId: string, private currentWorkspace: string,
    private readonly now: () => number = Date.now) {
    const base = new URL(baseUrl);
    if (base.protocol !== 'https:' || base.username || base.password) throw new Error('invalid_oauth_origin');
    if (!/^[0-9a-f-]{36}$/i.test(bindingId) || !bounded(deviceId, 128) || !bounded(currentWorkspace, 128)) {
      throw new Error('invalid_oauth_scope');
    }
    this.origin = base.origin;
  }

  get workspaceId(): string { return this.currentWorkspace; }

  async signInWithSpace(input: SpaceCodeExchange, signal: AbortSignal): Promise<void> {
    signal.throwIfAborted();
    this.begin();
    this.grant = undefined;
    this.handoff = undefined;
    try {
      if (!this.rpc.exchangeSpaceCode) throw new Error('space_exchange_unavailable');
      const reply = await this.rpc.exchangeSpaceCode({ ...input, workspace_uuid: this.workspaceId });
      signal.throwIfAborted();
      if (reply.status === 200 && fields(reply).workspace_uuid !== this.workspaceId) throw new Error('invalid_workspace_context');
      this.install(reply);
    } finally { this.busy = false; }
  }

  async signInWithFirstWorkspace(workspaceId: string, signal: AbortSignal): Promise<void> {
    signal.throwIfAborted();
    this.begin();
    try {
      const reply = await this.rpc.request({ method: 'POST', path: '/oauth/first-workspace',
        body: { workspace_uuid: workspaceId } });
      signal.throwIfAborted();
      if (reply.status === 200 && fields(reply).workspace_uuid !== workspaceId) throw new Error('invalid_workspace_context');
      this.install(reply);
      this.currentWorkspace = workspaceId;
    } finally { this.busy = false; }
  }

  async getExecutionDetail(input: InspectorExecutionRequest, signal?: AbortSignal): Promise<OAuthReply> {
    const assertCurrent = () => {
      signal?.throwIfAborted();
      this.assertOpen();
      if (this.busy || input.workspace_uuid !== this.workspaceId) throw new Error('workspace_forbidden');
    };
    assertCurrent();
    const token = await this.accessToken();
    assertCurrent();
    if (!this.rpc.getExecutionDetail) throw new Error('inspector_unavailable');
    const reply = await this.rpc.getExecutionDetail(input, token);
    assertCurrent();
    return reply;
  }

  async listProcessors(signal?: AbortSignal): Promise<{
    workspaceUuid: string; accountUuid: string; processors: readonly { id: string; label: string }[];
  }> {
    signal?.throwIfAborted();
    const workspaceUuid = this.workspaceId;
    const reply = await this.get('/api/v1/harness/processors');
    signal?.throwIfAborted();
    this.assertOpen();
    const { workspace_uuid, account_uuid, processors } = fields(reply);
    if (reply.status !== 200 || workspace_uuid !== workspaceUuid || this.workspaceId !== workspaceUuid
      || !bounded(account_uuid, 36) || !Array.isArray(processors)
      || !processors.every(item => item && bounded(item.id, 255) && typeof item.label === 'string')) {
      throw new Error('invalid_processor_directory');
    }
    return { workspaceUuid, accountUuid: account_uuid, processors: processors.map(({ id, label }) => ({ id, label })) };
  }

  async listWorkspaces(signal?: AbortSignal): Promise<readonly { id: string; label: string }[]> {
    const reply = await this.get('/api/v1/harness/workspaces');
    signal?.throwIfAborted();
    this.assertOpen();
    const { workspace_uuid, workspaces } = fields(reply);
    if (reply.status !== 200 || workspace_uuid !== this.workspaceId || !Array.isArray(workspaces)
      || !workspaces.every(item => item && bounded(item.id, 36) && typeof item.label === 'string')) {
      throw new Error('invalid_workspace_directory');
    }
    return workspaces.map(({ id, label }) => ({ id, label }));
  }

  async selectWorkspace(workspaceId: string, signal?: AbortSignal): Promise<void> {
    signal?.throwIfAborted();
    const token = await this.accessToken();
    this.begin();
    try {
      signal?.throwIfAborted();
      const reply = await this.rpc.request({ method: 'POST', path: '/api/v1/harness/workspaces/select',
        auth: { kind: 'oauth', token }, body: { workspace_uuid: workspaceId } });
      signal?.throwIfAborted();
      if (reply.status === 200 && fields(reply).workspace_uuid !== workspaceId) throw new Error('invalid_workspace_context');
      this.install(reply);
      this.currentWorkspace = workspaceId;
    } finally { this.busy = false; }
  }

  async signIn(username: string, password: string): Promise<{ state: 'ready' }
    | { state: 'handoff'; url: string; expiresAt: number }> {
    this.begin();
    this.grant = undefined;
    this.handoff = undefined;
    try {
      const reply = await this.token({ grant_type: 'password', username, password });
      this.assertOpen();
      const body = fields(reply);
      if (reply.status === 428 && body.code === 'totp_required') {
        if (body.handoff_ticket === undefined) throw new Error('oauth_handoff_unavailable');
        if (!bounded(body.handoff_ticket) || !bounded(body.handoff_url) || typeof body.expires_in !== 'number'
          || !Number.isInteger(body.expires_in) || body.expires_in < 1 || body.expires_in > 300) {
          throw new Error('invalid_oauth_handoff');
        }
        const url = new URL(body.handoff_url, this.origin);
        if (url.origin !== this.origin || url.username || url.password || url.hash
          || url.pathname !== '/oauth/handoff' || url.searchParams.getAll('ticket').length !== 1
          || url.searchParams.get('ticket') !== body.handoff_ticket) throw new Error('invalid_oauth_handoff');
        const expiresAt = this.now() + body.expires_in * 1000;
        this.handoff = { ticket: body.handoff_ticket, url: url.href, expiresAt };
        return { state: 'handoff', url: url.href, expiresAt };
      }
      this.install(reply);
      return { state: 'ready' };
    } finally { this.busy = false; }
  }

  async pollHandoff(): Promise<'pending' | 'ready'> {
    this.begin();
    try {
      const handoff = this.handoff;
      if (!handoff || this.now() >= handoff.expiresAt) {
        this.handoff = undefined;
        throw new Error('oauth_handoff_expired');
      }
      const reply = await this.token({ grant_type: 'urn:langbot:handoff', handoff_ticket: handoff.ticket });
      this.assertOpen();
      if (this.now() >= handoff.expiresAt) {
        this.handoff = undefined;
        throw new Error('oauth_handoff_expired');
      }
      if (fields(reply).code === 'authorization_pending' && (reply.status === 400 || reply.status === 428)) return 'pending';
      this.handoff = undefined;
      this.install(reply);
      return 'ready';
    } finally { this.busy = false; }
  }

  async accessToken({ refresh = false }: { refresh?: boolean } = {}): Promise<string> {
    this.assertOpen();
    if (this.busy) throw new Error('oauth_busy');
    if (this.refreshing) return (await this.refreshing).access;
    const grant = this.grant;
    if (!grant) throw new Error('oauth_sign_in_required');
    if (!refresh && grant.expiresAt > this.now() + 30_000) return grant.access;
    // A lost response can mean the server already rotated. Never resend the old
    // refresh token, since replay may revoke the whole family.
    this.grant = undefined;
    this.refreshing = this.token({ grant_type: 'refresh_token', refresh_token: grant.refresh })
      .then((reply) => this.install(reply, grant.refresh));
    try { return (await this.refreshing).access; }
    finally { this.refreshing = undefined; }
  }

  async get(path: string, query?: Record<string, string>): Promise<OAuthReply> {
    if (!/^\/api\/v1\/(?:[\w-]+\/)*[\w-]+$/.test(path)) throw new Error('invalid_rpc_path');
    const token = await this.accessToken();
    this.assertOpen();
    return this.rpc.request({ method: 'GET', path, query, headers: { 'X-Workspace-Id': this.workspaceId },
      auth: { kind: 'oauth', token } });
  }

  close(): void {
    this.closed = true;
    this.grant = undefined;
    this.handoff = undefined;
  }

  private begin(): void {
    this.assertOpen();
    if (this.busy || this.refreshing) throw new Error('oauth_busy');
    this.busy = true;
  }

  private assertOpen(): void { if (this.closed) throw new Error('oauth_closed'); }

  private async token(body: Record<string, string>): Promise<OAuthReply> {
    return this.rpc.request({ method: 'POST', path: tokenPath,
      body: { ...body, binding_id: this.bindingId, client_id: 'harness', device_id: this.deviceId,
        workspace_uuid: this.workspaceId } });
  }

  private install(reply: OAuthReply, previousRefresh?: string): Grant {
    this.assertOpen();
    if (reply.status !== 200) {
      const { code } = fields(reply);
      throw new Error(code === 'invalid_grant' || code === 'workspace_forbidden' ? code : 'oauth_grant_rejected');
    }
    const { access_token, refresh_token, expires_in } = fields(reply);
    if (!bounded(access_token) || !bounded(refresh_token) || previousRefresh === refresh_token
      || typeof expires_in !== 'number' || !Number.isInteger(expires_in) || expires_in <= 0 || expires_in > 3600) {
      throw new Error('invalid_oauth_grant');
    }
    return this.grant = { access: access_token, refresh: refresh_token, expiresAt: this.now() + expires_in * 1000 };
  }
}
