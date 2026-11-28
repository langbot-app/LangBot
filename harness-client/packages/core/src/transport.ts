import { hmac } from '@noble/hashes/hmac.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { concatBytes } from '@noble/hashes/utils.js';
import { derive, open, seal } from './crypto/suite.js';
import { conversationScopeKey, makeMessageRequest, type ProcessorSelection } from './conversations.js';

const encoder = new TextEncoder();
const decoder = new TextDecoder();
const info = encoder.encode('langbot-harness-hts1');

export interface Hs1 {
  v: 1;
  kid: string;
  e_h: string;
  ts: number;
  nonce_s: string;
  sig_h: string;
}

export interface Hs2 {
  v: 1;
  e_c: string;
  sig_c: string;
  confirm: string;
}

export interface Hs1Options {
  /** Registration pin key ID. A new key requires an updated pin. */
  expectedKid?: string;
  /** Pinned instance Ed25519 public key. */
  serverSigningKey: CryptoKey;
  /** Pinned instance X25519 public key. */
  serverStaticKey: CryptoKey;
  clientStaticKey: CryptoKey;
  clientSigningKey: CryptoKey;
  seenNonces?: Set<string>;
  nowSeconds?: number;
}

export interface Hts1Session {
  clientToHost: Uint8Array;
  hostToClient: Uint8Array;
  confirmation: Uint8Array;
}

export interface Hs1Result { response: Hs2; session: Hts1Session }

function fromBase64(value: string): Uint8Array {
  const raw = atob(value);
  return Uint8Array.from(raw, (char) => char.charCodeAt(0));
}

function toBase64(value: Uint8Array): string {
  let raw = '';
  for (const byte of value) raw += String.fromCharCode(byte);
  return btoa(raw);
}

function arrayBuffer(value: Uint8Array): ArrayBuffer {
  return value.slice().buffer as ArrayBuffer;
}

function x25519Algorithm() { return { name: 'X25519' } as Algorithm; }

/** Transcript for the server's first flight. e_c is not known to the server yet. */
export function makeHandshakeTranscript(hs1: Pick<Hs1, 'v' | 'kid' | 'e_h' | 'ts' | 'nonce_s'>): string {
  return `HTS1/HS1\n${hs1.v}\n${hs1.kid}\n${hs1.ts}\n${hs1.nonce_s}\n${hs1.e_h}`;
}

function fullTranscript(hs1: Hs1, e_c: string): Uint8Array {
  return encoder.encode(`${makeHandshakeTranscript(hs1)}\n${e_c}`);
}

export function confirmationFor(key: Uint8Array, hs1: Hs1, e_c: string): Uint8Array {
  return hmac(sha256, key, concatBytes(info, fullTranscript(hs1, e_c)));
}

export async function verifyConfirmation(key: Uint8Array, hs1: Hs1, e_c: string, received: string, seenNonces: Set<string>): Promise<boolean> {
  if (seenNonces.has(hs1.nonce_s)) throw new Error('nonce_replay');
  // Used by independently implemented peers to verify the confirmation value.
  const expected = confirmationFor(key, hs1, e_c);
  const expectedText = toBase64(expected);
  if (received !== expectedText) throw new Error('confirmation_mismatch');
  seenNonces.add(hs1.nonce_s);
  return true;
}

export async function acceptHs1(hs1: Hs1, options: Hs1Options): Promise<Hs1Result> {
  if (hs1.v !== 1 || !hs1.kid || !hs1.nonce_s) throw new Error('invalid_hs1');
  if (options.expectedKid !== undefined && hs1.kid !== options.expectedKid) throw new Error('server_key_id_mismatch');
  const now = options.nowSeconds ?? Math.floor(Date.now() / 1000);
  if (!Number.isSafeInteger(hs1.ts) || Math.abs(now - hs1.ts) > 60) throw new Error('hs1_expired');
  if (options.seenNonces?.has(hs1.nonce_s)) throw new Error('nonce_replay');

  const serverEphemeralBytes = fromBase64(hs1.e_h);
  if (serverEphemeralBytes.length !== 32) throw new Error('invalid_server_ephemeral');
  const hostSignature = fromBase64(hs1.sig_h);
  const hostTranscript = encoder.encode(makeHandshakeTranscript(hs1));
  if (!await crypto.subtle.verify('Ed25519', options.serverSigningKey, arrayBuffer(hostSignature), arrayBuffer(hostTranscript))) {
    throw new Error('server_signature_mismatch');
  }

  const clientEphemeral = await crypto.subtle.generateKey(x25519Algorithm(), true, ['deriveBits']) as CryptoKeyPair;
  const clientEphemeralBytes = new Uint8Array(await crypto.subtle.exportKey('raw', clientEphemeral.publicKey));
  const clientEphemeralText = toBase64(clientEphemeralBytes);
  const serverEphemeral = await crypto.subtle.importKey('raw', arrayBuffer(serverEphemeralBytes), x25519Algorithm(), false, []);
  const dh1 = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: serverEphemeral } as EcdhKeyDeriveParams, clientEphemeral.privateKey, 256));
  const dh2 = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: options.serverStaticKey } as EcdhKeyDeriveParams, clientEphemeral.privateKey, 256));
  const dh3 = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: serverEphemeral } as EcdhKeyDeriveParams, options.clientStaticKey, 256));
  const transcript = fullTranscript(hs1, clientEphemeralText);
  const session = derive(concatBytes(dh1, dh2, dh3), hs1.kid, transcript);
  const signaturePayload = concatBytes(encoder.encode('HTS1/HS2\n'), transcript);
  const clientSignature = new Uint8Array(await crypto.subtle.sign('Ed25519', options.clientSigningKey, signaturePayload));
  const response: Hs2 = {
    v: 1,
    e_c: clientEphemeralText,
    sig_c: toBase64(clientSignature),
    confirm: toBase64(confirmationFor(session.confirmation, hs1, clientEphemeralText)),
  };
  options.seenNonces?.add(hs1.nonce_s);
  return { response, session };
}

/** Sliding window against replayed and excessively old 64-bit frame sequence numbers. */
export class SequenceWindow {
  private highest = -1n;
  private readonly accepted = new Set<bigint>();
  constructor(private readonly width = 1024) {
    if (!Number.isInteger(width) || width < 1) throw new RangeError('window width must be positive');
  }

  accept(sequence: bigint): boolean {
    if (!this.wouldAccept(sequence)) return false;
    this.accepted.add(sequence);
    if (sequence > this.highest) this.highest = sequence;
    const floor = this.highest - BigInt(this.width) + 1n;
    for (const old of this.accepted) if (old < floor) this.accepted.delete(old);
    return true;
  }

  wouldAccept(sequence: bigint): boolean {
    if (typeof sequence !== 'bigint' || sequence < 0n || sequence >= 2n ** 64n) return false;
    if (this.highest >= 0n && sequence <= this.highest - BigInt(this.width)) return false;
    return !this.accepted.has(sequence);
  }
}

export interface Hts1Frame { v: 1; kid: string; seq: string; kind: 'ws'; box: string }

export class SecureChannel {
  private sendSequence = 0n;
  private readonly receiveWindow = new SequenceWindow();
  constructor(private readonly keys: Hts1Session, private readonly kid: string) {}

  encode(value: unknown): Hts1Frame {
    const seq = this.sendSequence++;
    return { v: 1, kid: this.kid, seq: seq.toString(), kind: 'ws', box: toBase64(seal(this.keys.clientToHost, seq, encoder.encode(JSON.stringify(value)))) };
  }

  decode(frame: Hts1Frame): unknown {
    if (frame.v !== 1 || frame.kid !== this.kid || frame.kind !== 'ws' || !/^(0|[1-9][0-9]*)$/.test(frame.seq)) {
      throw new Error('invalid_frame');
    }
    const seq = BigInt(frame.seq);
    if (!this.receiveWindow.wouldAccept(seq)) throw new Error('sequence_replay');
    try {
      const plaintext = open(this.keys.hostToClient, seq, fromBase64(frame.box));
      this.receiveWindow.accept(seq);
      return JSON.parse(decoder.decode(plaintext));
    } catch (error) {
      throw new Error('frame_authentication_failed', { cause: error });
    }
  }
}

export interface SecureSocket {
  send(frame: Hts1Frame): void;
  close(): void;
  onFrame(listener: (frame: Hts1Frame) => void): void;
  onClose(listener: () => void): void;
}

export type SecureSocketFactory = () => Promise<{ socket: SecureSocket; channel: SecureChannel }>;

type NativeSocketFactory = (url: string) => WebSocket;

class BrowserSecureSocket implements SecureSocket {
  private frameListener?: (frame: Hts1Frame) => void;
  private closeListener?: () => void;

  constructor(private readonly ws: WebSocket) {
    ws.addEventListener('message', (event) => {
      if (typeof event.data !== 'string') return;
      try { this.frameListener?.(JSON.parse(event.data) as Hts1Frame); } catch { /* discard malformed wire data */ }
    });
    ws.addEventListener('close', () => this.closeListener?.());
  }

  send(frame: Hts1Frame): void {
    if (this.ws.readyState !== 1) throw new Error('websocket_not_open');
    this.ws.send(JSON.stringify(frame));
  }
  close(): void { this.ws.close(); }
  onFrame(listener: (frame: Hts1Frame) => void): void { this.frameListener = listener; }
  onClose(listener: () => void): void {
    this.closeListener = listener;
    if (this.ws.readyState === 3) listener();
  }
}

/** Opens a browser WebSocket, completes plain HS1/HS2, then exposes encrypted frames only. */
export function createWebSocketSecureSocketFactory(
  url: string,
  options: Omit<Hs1Options, 'seenNonces'> & { seenNonces?: Set<string>; timeoutMs?: number },
  createSocket: NativeSocketFactory = (endpoint) => new WebSocket(endpoint),
): SecureSocketFactory {
  const seenNonces = options.seenNonces ?? new Set<string>();
  const timeoutMs = options.timeoutMs ?? 30_000;
  return async () => {
    const ws = createSocket(url);
    try {
      // Observe the first server flight before waiting for any separate open event.
      const event = await new Promise<MessageEvent>((resolve, reject) => {
        const cleanup = () => {
          clearTimeout(timer);
          ws.removeEventListener('message', onMessage);
          ws.removeEventListener('error', onFailure);
          ws.removeEventListener('close', onFailure);
        };
        const onMessage = (message: MessageEvent) => { cleanup(); resolve(message); };
        const onFailure = () => { cleanup(); reject(new Error('websocket_connection_failed')); };
        const timer = setTimeout(() => { cleanup(); reject(new Error('websocket_handshake_timeout')); }, timeoutMs);
        ws.addEventListener('message', onMessage);
        ws.addEventListener('error', onFailure);
        ws.addEventListener('close', onFailure);
        if (ws.readyState >= 2) onFailure();
      });
      if (typeof event.data !== 'string') throw new Error('invalid_hs1');
      const hs1 = JSON.parse(event.data) as (Hs1 & { type?: unknown }) | null;
      if (hs1?.type === 'challenge') throw new Error('unsupported_legacy_hts1_handshake');
      if (!hs1 || typeof hs1 !== 'object' || typeof hs1.ts !== 'number'
        || typeof hs1.kid !== 'string' || typeof hs1.nonce_s !== 'string'
        || typeof hs1.e_h !== 'string' || typeof hs1.sig_h !== 'string') throw new Error('invalid_hs1');
      const { response, session } = await acceptHs1(hs1, { ...options, seenNonces });
      if (ws.readyState !== 1) throw new Error('websocket_connection_failed');
      ws.send(JSON.stringify(response));
      return { socket: new BrowserSecureSocket(ws), channel: new SecureChannel(session, hs1.kid) };
    } catch (error) {
      ws.close();
      throw error;
    }
  };
}

/** Connection lifecycle wrapper; each factory invocation must open a fresh socket and HTS1 session. */
type AuthenticatedConnection = Awaited<ReturnType<SecureSocketFactory>> & { proof: string };

export class ReconnectingHarnessTransport {
  private connection?: AuthenticatedConnection;
  private connecting?: Promise<AuthenticatedConnection>;
  private cancelAuthentication?: () => void;
  private closed = false;
  private readonly scope: string;
  private readonly messageListeners = new Set<(message: unknown) => void>();

  constructor(private readonly selection: ProcessorSelection, private readonly factory: SecureSocketFactory,
    private readonly accessToken: () => Promise<string>, private readonly authTimeoutMs = 15_000,
    private readonly authKind: 'user_token' | 'oauth' = 'user_token') {
    this.selection = { ...selection };
    this.scope = conversationScopeKey(this.selection);
  }

  async send(selection: ProcessorSelection, conversationId: string, messageId: string, content: unknown): Promise<void> {
    if (this.closed) throw new Error('transport_closed');
    if (conversationScopeKey(selection) !== this.scope) throw new Error('processor_session_mismatch');
    const request = makeMessageRequest(this.selection, conversationId, messageId, content);
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const connection = await this.getConnection();
      if (this.closed) throw new Error('transport_closed');
      const frame = connection.channel.encode({ ...request, ts: Math.floor(Date.now() / 1000), nonce: messageId,
        csrf_token: connection.proof });
      try {
        connection.socket.send(frame);
        return;
      } catch (error) {
        if (this.connection === connection) this.connection = undefined;
        connection.socket.close();
        if (attempt === 1 || this.closed) throw error;
      }
    }
  }

  async reconnect(): Promise<void> {
    this.disconnect();
    if (this.closed) throw new Error('transport_closed');
    await this.getConnection();
  }

  disconnect(): void {
    const connection = this.connection;
    this.connection = undefined;
    connection?.socket.close();
  }

  close(): void {
    this.closed = true;
    this.cancelAuthentication?.();
    this.disconnect();
  }

  onMessage(listener: (message: unknown) => void): () => void {
    this.messageListeners.add(listener);
    return () => this.messageListeners.delete(listener);
  }

  private async getConnection() {
    if (this.closed) throw new Error('transport_closed');
    if (this.connection) return this.connection;
    if (!this.connecting) this.connecting = this.openAuthenticated().finally(() => { this.connecting = undefined; });
    return this.connecting;
  }

  private async openAuthenticated(): Promise<AuthenticatedConnection> {
    const token = await this.accessToken();
    if (!token?.trim()) throw new Error('access_token_required');
    if (this.closed) throw new Error('transport_closed');
    const { socket, channel } = await this.factory();
    if (this.closed) { socket.close(); throw new Error('transport_closed'); }
    return new Promise((resolve, reject) => {
      let pending = true;
      let current: AuthenticatedConnection | undefined;
      const settle = () => {
        pending = false;
        clearTimeout(timeout);
        this.cancelAuthentication = undefined;
      };
      const fail = (error: unknown) => {
        if (!pending) return;
        settle();
        reject(error);
        socket.close();
      };
      const timeout = setTimeout(() => fail(new Error('chat_authentication_timeout')), this.authTimeoutMs);
      this.cancelAuthentication = () => fail(new Error('transport_closed'));
      socket.onFrame((frame) => {
        if (!pending && (!current || this.connection !== current)) return;
        let message: unknown;
        try { message = channel.decode(frame); } catch { return; }
        if (!pending) {
          for (const listener of this.messageListeners) listener(message);
          return;
        }
        const auth = message as Record<string, unknown> | null;
        if (auth?.type !== 'authenticated' || auth.account_uuid !== this.selection.accountUuid
          || auth.workspace_uuid !== this.selection.workspaceUuid
          || typeof auth.csrf_token !== 'string' || !auth.csrf_token.trim()) {
          fail(new Error('chat_authentication_rejected'));
          return;
        }
        settle();
        current = { socket, channel, proof: auth.csrf_token };
        this.connection = current;
        resolve(current);
      });
      socket.onClose(() => {
        if (current && this.connection === current) this.connection = undefined;
        fail(new Error('chat_authentication_disconnected'));
      });
      if (!pending) return;
      try {
        socket.send(channel.encode({ type: 'authenticate', auth: { kind: this.authKind, token },
          workspace_uuid: this.selection.workspaceUuid }));
      } catch (error) { fail(error); }
    });
  }
}
