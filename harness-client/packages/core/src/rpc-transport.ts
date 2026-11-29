import { open, seal } from './crypto/suite.js';
import { acceptHs1, type Hs1Options } from './transport.js';

const encoder = new TextEncoder();
const decoder = new TextDecoder();
const toBase64 = (value: Uint8Array) => {
  let raw = '';
  for (const byte of value) raw += String.fromCharCode(byte);
  return btoa(raw);
};
const fromBase64 = (value: string) => Uint8Array.from(atob(value), (char) => char.charCodeAt(0));

export interface HttpRpcPin {
  baseUrl: string;
  harnessId: string;
  deviceKid: string;
  kid: string;
}

export interface HttpRpcOptions extends Omit<Hs1Options, 'seenNonces'> {
  relayOrigin?: string;
  fetch?: typeof fetch;
  seenNonces?: Set<string>;
  timeoutMs?: number;
  requestId?: () => string;
}

export interface HttpRpcCall {
  method: 'GET' | 'POST';
  path: string;
  headers?: Record<string, string>;
  query?: Record<string, string>;
  auth?: { kind: 'oauth'; token: string };
  body?: Record<string, string>;
}

export interface InspectorExecutionRequest {
  execution_id: string;
  workspace_uuid: string;
  processor_uuid: string;
  conversation_id: string;
  section?: 'overview' | 'inputs' | 'outputs' | 'deliveries' | 'conversation' | 'events' | 'llm_calls' | 'tool_calls' | 'errors';
  offset?: number;
  limit?: number;
}

interface RpcFrame { v: 1; kid: string; seq: string; kind: 'rpc'; box: string }

/** One-request HTS1 HTTP transport. Application credentials exist only in the encrypted request body. */
export class Hts1HttpRpcTransport {
  private readonly origin: string;
  private readonly fetcher: typeof fetch;
  private readonly seenNonces: Set<string>;
  private readonly timeoutMs: number;
  private readonly requestId: () => string;

  constructor(private readonly pin: HttpRpcPin, private readonly options: HttpRpcOptions) {
    const base = new URL(pin.baseUrl);
    if (base.protocol !== 'https:' || base.username || base.password || base.search || base.hash) {
      throw new Error('invalid_rpc_origin');
    }
    if (!pin.harnessId || !pin.deviceKid || !pin.kid || options.expectedKid !== pin.kid) {
      throw new Error('invalid_rpc_pin');
    }
    const relay = options.relayOrigin === undefined ? undefined : new URL(options.relayOrigin);
    if (relay && (relay.protocol !== 'https:' || relay.href !== `${relay.origin}/`)) {
      throw new Error('invalid_relay_origin');
    }
    this.origin = relay?.origin ?? base.origin;
    this.fetcher = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
    this.seenNonces = options.seenNonces ?? new Set();
    this.timeoutMs = options.timeoutMs ?? 15_000;
    this.requestId = options.requestId ?? (() => crypto.randomUUID());
  }

  async request(input: HttpRpcCall): Promise<{ status: number; body: unknown }> {
    if (!['GET', 'POST'].includes(input.method) || !/^\/(?:[\w-]+\/)*[\w-]+$/.test(input.path)) {
      throw new Error('invalid_rpc_path');
    }
    const method = this.toRpcMethod(input);
    return this.call(method, this.toParams(input, method));
  }

  async exchangeSpaceCode(input: {
    code: string; code_verifier: string; redirect_uri: string; workspace_uuid: string; account_uuid: string;
  }) {
    return this.call('oauth.space_code', input);
  }

  async getExecutionDetail(input: InspectorExecutionRequest, accessToken: string) {
    return this.call('monitoring.execution.detail', { ...input, access_token: accessToken });
  }

  async getKeyRotation() {
    return this.call('instance.key_rotation.get', {});
  }

  async enrollDevice(accessToken: string, expected: {
    instanceUuid: string; deviceId: string; workspaceUuid: string; x25519_pub: string; ed25519_pub: string;
  }): Promise<void> {
    const reply = await this.call('device.enroll', { access_token: accessToken, workspace_uuid: expected.workspaceUuid });
    if (reply.status !== 200) throw new Error('device_enrollment_failed');
    const receipt = reply.body as { metadata?: unknown; signature?: unknown } | null;
    const metadata = ['HTS1-device-enroll-v1', expected.instanceUuid, this.pin.kid, this.pin.harnessId,
      expected.deviceId, this.pin.deviceKid, expected.x25519_pub, expected.ed25519_pub, expected.workspaceUuid];
    if (!Array.isArray(receipt?.metadata) || receipt.metadata.length !== metadata.length
      || metadata.some((value, index) => value !== (receipt.metadata as unknown[])[index])
      || typeof receipt.signature !== 'string' || !/^[A-Za-z0-9+/]{86}==$/.test(receipt.signature)
      || !await crypto.subtle.verify('Ed25519', this.options.serverSigningKey, fromBase64(receipt.signature),
        encoder.encode(JSON.stringify(metadata)))) throw new Error('invalid_device_receipt');
  }

  async acknowledgeKeyRotation(rotationId: string) {
    return this.call('instance.key_rotation.ack', { rotation_id: rotationId, new_kid: this.pin.kid });
  }

  private async call(method: string, params: Record<string, unknown>): Promise<{ status: number; body: unknown }> {
    const id = this.requestId();
    if (!id || id.length > 128) throw new Error('invalid_rpc_id');
    const encryptedRequest = { v: 1, id, method, params };

    const handshakeResponse = await this.fetchJson('/api/v1/harness/rpc/handshake', {
      v: 1, harness_id: this.pin.harnessId, device_kid: this.pin.deviceKid, pinned_kid: this.pin.kid,
    });
    const hs1 = handshakeResponse.hs1 as Parameters<typeof acceptHs1>[0] | undefined;
    if (!hs1 || typeof hs1.nonce_s !== 'string') throw new Error('invalid_hs1');
    const { response: hs2, session } = await acceptHs1(hs1, { ...this.options, seenNonces: this.seenNonces });
    const plaintext = encoder.encode(JSON.stringify(encryptedRequest));
    const requestFrame: RpcFrame = {
      v: 1, kid: hs1.kid, seq: '0', kind: 'rpc',
      box: toBase64(seal(session.clientToHost, 0n, plaintext)),
    };
    const outer = await this.fetchJson('/api/v1/harness/rpc', {
      v: 1, harness_id: this.pin.harnessId, device_kid: this.pin.deviceKid, pinned_kid: this.pin.kid,
      nonce_s: hs1.nonce_s, hs2, frame: requestFrame,
    });
    const frame = outer.frame as RpcFrame | undefined;
    if (!frame || frame.v !== 1 || frame.kid !== hs1.kid || frame.kind !== 'rpc' || frame.seq !== '0'
      || typeof frame.box !== 'string') throw new Error('invalid_rpc_response_frame');
    let reply: unknown;
    try {
      reply = JSON.parse(decoder.decode(open(session.hostToClient, 0n, fromBase64(frame.box))));
    } catch (error) { throw new Error('rpc_response_authentication_failed', { cause: error }); }
    const record = reply as Record<string, unknown> | null;
    if (!record || record.v !== 1 || record.id !== id || typeof record.ok !== 'boolean') {
      throw new Error('invalid_rpc_response');
    }
    if (!record.ok) {
      const err = record.error as Record<string, unknown> | undefined;
      const code = typeof err?.code === 'string' ? err.code : 'rpc_failed';
      const details = err?.details && typeof err.details === 'object' ? err.details as Record<string, unknown> : {};
      if (code === 'interaction_required') return { status: 428, body: { ...details, code: 'totp_required' } };
      const status = code === 'invalid_grant' || code === 'refresh_token_reuse' ? 401
        : code === 'workspace_forbidden' || code === 'insufficient_scope' ? 403
        : code === 'execution_not_found' ? 404 : code === 'rpc_response_too_large' ? 413 : 400;
      return { status, body: { ...details, code } };
    }
    return { status: 200, body: record.result };
  }

  private toRpcMethod(input: HttpRpcCall): string {
    if (input.path === '/oauth/first-workspace' && input.method === 'POST') return 'oauth.first_workspace';
    if (input.path === '/api/v1/harness/processors' && input.method === 'GET') return 'processor.list';
    if (input.path === '/api/v1/harness/workspaces' && input.method === 'GET') return 'workspace.list';
    if (input.path === '/api/v1/harness/workspaces/select' && input.method === 'POST') return 'workspace.select';
    if (input.path === '/oauth/token' && input.method === 'POST') {
      switch (input.body?.grant_type) {
        case 'password': return 'oauth.password';
        case 'refresh_token': return 'oauth.refresh';
        case 'urn:langbot:handoff': return 'oauth.handoff.poll';
        default: throw new Error('unsupported_rpc_method');
      }
    }
    return 'workspace.call';
  }

  private toParams(input: HttpRpcCall, rpcMethod: string): Record<string, unknown> {
    const body = input.body ?? {};
    if (rpcMethod === 'oauth.first_workspace') return { workspace_uuid: body.workspace_uuid };
    if (rpcMethod === 'workspace.list' || rpcMethod === 'workspace.select' || rpcMethod === 'processor.list') return {
      access_token: input.auth?.token,
      ...(rpcMethod === 'workspace.select' ? { workspace_uuid: body.workspace_uuid } : {}),
    };
    if (rpcMethod === 'oauth.password') return {
      email: body.email ?? body.username,
      password: body.password,
      workspace_uuid: body.workspace_uuid,
    };
    if (rpcMethod === 'oauth.refresh') return { refresh_token: body.refresh_token };
    if (rpcMethod === 'oauth.handoff.poll') return { handoff_ticket: body.handoff_ticket };
    return {
      method: input.method,
      path: input.path,
      query: input.query ?? {},
      headers: input.headers ?? {},
      body,
      access_token: input.auth?.token,
    };
  }

  private async fetchJson(path: string, body: unknown): Promise<Record<string, unknown>> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    try {
      const response = await this.fetcher(new URL(path, this.origin), {
        method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(body), signal: controller.signal,
        cache: 'no-store', credentials: 'omit', redirect: 'error',
      });
      const parsed: unknown = await response.json();
      if (!response.ok) {
        if (response.status === 410 && (parsed as Record<string, unknown> | null)?.code === 'key_retired') {
          throw new Error('key_retired');
        }
        throw new Error(`rpc_http_rejected:${response.status}`);
      }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('invalid_rpc_http_response');
      return parsed as Record<string, unknown>;
    } finally { clearTimeout(timer); }
  }
}
