import type { EnrolledChatDevice } from './bound-chat.js';

type BindingIdentity = { instance_uuid: string; harness_id: string };

export interface DeviceKeys {
  publicKeys: { x25519_pub: string; ed25519_pub: string };
  clientStaticKey: CryptoKey;
  clientSigningKey: CryptoKey;
}

/** Generate device keys locally; only the public keys can be exported. */
export async function generateDeviceKeys(): Promise<DeviceKeys> {
  const [agreement, signing] = await Promise.all([
    crypto.subtle.generateKey('X25519', false, ['deriveBits']) as Promise<CryptoKeyPair>,
    crypto.subtle.generateKey('Ed25519', false, ['sign', 'verify']) as Promise<CryptoKeyPair>,
  ]);
  const encode = async (key: CryptoKey) => btoa(String.fromCharCode(
    ...new Uint8Array(await crypto.subtle.exportKey('raw', key)),
  ));
  return {
    publicKeys: { x25519_pub: await encode(agreement.publicKey), ed25519_pub: await encode(signing.publicKey) },
    clientStaticKey: agreement.privateKey, clientSigningKey: signing.privateKey,
  };
}

function deviceKey(binding: BindingIdentity, deviceKid: string): [string, string, string] {
  const key: [string, string, string] = [binding.instance_uuid, binding.harness_id, deviceKid];
  if (key.some((part) => !part.trim() || part.length > 128)) throw new Error('invalid_device_identity');
  return key;
}

function validatePrivateKey(key: CryptoKey, algorithm: string, usage: KeyUsage): void {
  if (key.type !== 'private' || key.extractable || key.algorithm.name !== algorithm
    || key.usages.length !== 1 || key.usages[0] !== usage) throw new Error('invalid_device_key');
}

/** Stores browser-owned private keys as CryptoKey handles, never as key bytes. */
export class BrowserDeviceKeys {
  private constructor(private readonly db: IDBDatabase) {}

  static open(name = 'langbot-harness-device-keys'): Promise<BrowserDeviceKeys> {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open(name, 1);
      request.onupgradeneeded = () => request.result.createObjectStore('devices');
      request.onerror = () => reject(request.error);
      request.onsuccess = () => {
        const db = request.result;
        db.onversionchange = () => db.close();
        resolve(new BrowserDeviceKeys(db));
      };
    });
  }

  close(): void { this.db.close(); }

  /** Store a key pair only after the server assigns its device ID. */
  async save(binding: BindingIdentity, deviceKid: string, deviceId: string, keys: DeviceKeys): Promise<void> {
    const key = deviceKey(binding, deviceKid);
    if (!deviceId.trim() || deviceId.length > 128) throw new Error('invalid_device_identity');
    const { clientStaticKey, clientSigningKey } = keys;
    validatePrivateKey(clientStaticKey, 'X25519', 'deriveBits');
    validatePrivateKey(clientSigningKey, 'Ed25519', 'sign');
    await this.write((store) => { store.add({ deviceId, clientStaticKey, clientSigningKey }, key); });
  }

  async load(binding: BindingIdentity, deviceKid: string): Promise<(EnrolledChatDevice & { deviceId: string }) | undefined> {
    const key = deviceKey(binding, deviceKid);
    return new Promise((resolve, reject) => {
      const request = this.db.transaction('devices').objectStore('devices').get(key);
      request.onerror = () => reject(request.error);
      request.onsuccess = () => {
        const keys = request.result as (Pick<DeviceKeys, 'clientStaticKey' | 'clientSigningKey'> & { deviceId: string }) | undefined;
        resolve(keys && { ...keys, instanceUuid: key[0], harnessId: key[1], deviceKid: key[2] });
      };
    });
  }

  async remove(binding: BindingIdentity, deviceKid: string): Promise<void> {
    const key = deviceKey(binding, deviceKid);
    await this.write((store) => { store.delete(key); });
  }

  private write(operation: (store: IDBObjectStore) => void): Promise<void> {
    return new Promise((resolve, reject) => {
      const tx = this.db.transaction('devices', 'readwrite');
      tx.oncomplete = () => resolve();
      tx.onabort = () => reject(tx.error ?? new Error('device_storage_aborted'));
      operation(tx.objectStore('devices'));
    });
  }
}
