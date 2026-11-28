import assert from 'node:assert/strict';
import { test } from 'node:test';
import { derive, open, seal } from '../dist/crypto/suite.js';

const ikm = Buffer.from('input key material');
const transcript = Buffer.from('transcript');
const plaintext = Buffer.from('private payload');
const pythonBox = Buffer.from('fe490cd003a1f89eb260167c3a6c7efeefa22b1f891309eb304959a488901e', 'hex');
const hex = (bytes) => Buffer.from(bytes).toString('hex');

test('matches the LangBot Python HKDF and ciphertext vector byte for byte', () => {
  const { clientToHost, hostToClient, confirmation } = derive(ikm, 'key-1', transcript);
  assert.equal(hex(clientToHost), '6f07cf38ebf21cf9a29c91a10912ed8c2477453ec55aa3873978b7c5ba4b06d9');
  assert.equal(hex(hostToClient), 'bb720db544f22002804b787dfb32dbdc299eabb64e41cca7b8ddfdcdd62c4229');
  assert.equal(hex(confirmation), '0146123d523cdeb898867cf8c177c36a25866128c1db9256e9d023482002d28c');
  assert.equal(hex(seal(clientToHost, 7n, plaintext)), hex(pythonBox));
  assert.deepEqual(Buffer.from(open(clientToHost, 7n, pythonBox)), plaintext);
});

test('rejects modified ciphertext, the wrong direction and the wrong sequence', () => {
  const { clientToHost, hostToClient } = derive(ikm, 'key-1', transcript);
  const changed = Buffer.from(pythonBox);
  changed[0] ^= 1;
  assert.throws(() => open(clientToHost, 7n, changed));
  assert.throws(() => open(hostToClient, 7n, pythonBox));
  assert.throws(() => open(clientToHost, 8n, pythonBox));
});

test('supports the full unsigned 64-bit sequence range without Number rounding', () => {
  const { clientToHost } = derive(ikm, 'key-1', transcript);
  const max = 2n ** 64n - 1n;
  const box = seal(clientToHost, max, plaintext);
  assert.deepEqual(Buffer.from(open(clientToHost, max, box)), plaintext);
  assert.throws(() => open(clientToHost, max - 1n, box));
  for (const seq of [-1n, max + 1n, 7, true]) {
    assert.throws(() => seal(clientToHost, seq, plaintext), RangeError);
  }
  assert.throws(() => seal(new Uint8Array(31), 0n, plaintext), RangeError);
});
