import type { RegistrationLink } from '@langbot-harness/core/registration';

export type BoundInstance = Pick<RegistrationLink,
  'instance_uuid' | 'base_url' | 'label' | 'kind' | 'kid' | 'pub_x25519' | 'pub_ed25519'> & {
  harness_id: string; registered_at: number; deviceId?: string; deviceKid?: string;
  accountAuthorized?: true;
  initialWorkspaceId?: string;
  keyRetired?: true;
  rotationAck?: string;
};

export class InstanceRegistry {
  private constructor(private readonly db: IDBDatabase) {}

  close(): void { this.db.close(); }

  static open(): Promise<InstanceRegistry> {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open('langbot-harness-registry', 1);
      request.onupgradeneeded = () => request.result.createObjectStore('instances', { keyPath: 'instance_uuid' });
      request.onsuccess = () => {
        request.result.onversionchange = () => request.result.close();
        resolve(new InstanceRegistry(request.result));
      };
      request.onerror = () => reject(request.error);
    });
  }

  list(): Promise<BoundInstance[]> {
    return requestResult(this.db.transaction('instances').objectStore('instances').getAll());
  }

  async save(instance: BoundInstance, signal?: AbortSignal): Promise<void> {
    signal?.throwIfAborted();
    const tx = this.db.transaction('instances', 'readwrite');
    tx.objectStore('instances').put(instance);
    const abort = () => { try { tx.abort(); } catch { /* Already completed. */ } };
    signal?.addEventListener('abort', abort, { once: true });
    try { await transactionResult(tx); }
    finally { signal?.removeEventListener('abort', abort); }
  }

  /** Compare the binding and key state in the write transaction so another tab cannot roll it back. */
  async updatePin(previous: BoundInstance, next: BoundInstance): Promise<void> {
    const tx = this.db.transaction('instances', 'readwrite');
    const completed = transactionResult(tx);
    const store = tx.objectStore('instances');
    const request = store.get(previous.instance_uuid);
    let conflict = false;
    request.onsuccess = () => {
      const current: BoundInstance | undefined = request.result;
      if (!current || current.harness_id !== previous.harness_id || current.deviceId !== previous.deviceId
        || current.kid !== previous.kid || current.keyRetired !== previous.keyRetired
        || current.rotationAck !== previous.rotationAck) { conflict = true; tx.abort(); return; }
      store.put(next);
    };
    try { await completed; }
    catch (error) { if (conflict) throw new Error('pin_changed_in_another_window'); throw error; }
  }

  remove(instanceId: string): Promise<void> {
    const tx = this.db.transaction('instances', 'readwrite');
    tx.objectStore('instances').delete(instanceId);
    return transactionResult(tx);
  }
}

function requestResult<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function transactionResult(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onabort = () => reject(tx.error ?? new Error('registry_transaction_aborted'));
    tx.onerror = () => reject(tx.error ?? new Error('registry_transaction_failed'));
  });
}
