import { xchacha20poly1305 } from '@noble/ciphers/chacha.js';
import { hkdf } from '@noble/hashes/hkdf.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { concatBytes } from '@noble/hashes/utils.js';

const encoder = new TextEncoder();
const info = encoder.encode('langbot-harness-hts1');
const keyLength = 32;

export function derive(ikm: Uint8Array, kid: string, transcript: Uint8Array) {
  const salt = sha256(concatBytes(info, encoder.encode(kid), transcript));
  const output = hkdf(sha256, ikm, salt, info, 3 * keyLength);
  return {
    clientToHost: output.slice(0, keyLength),
    hostToClient: output.slice(keyLength, 2 * keyLength),
    confirmation: output.slice(2 * keyLength),
  };
}

function cipher(key: Uint8Array, sequence: bigint) {
  if (key.length !== keyLength) throw new RangeError('key must be 32 bytes');
  if (typeof sequence !== 'bigint' || sequence < 0n || sequence >= 2n ** 64n) {
    throw new RangeError('sequence must be an unsigned 64-bit bigint');
  }
  const nonce = new Uint8Array(24);
  new DataView(nonce.buffer).setBigUint64(16, sequence, false);
  return xchacha20poly1305(key, nonce);
}

/** The transport must use a distinct sequence for each frame under the same key. */
export function seal(key: Uint8Array, sequence: bigint, plaintext: Uint8Array) {
  return cipher(key, sequence).encrypt(plaintext);
}

export function open(key: Uint8Array, sequence: bigint, ciphertext: Uint8Array) {
  return cipher(key, sequence).decrypt(ciphertext);
}
