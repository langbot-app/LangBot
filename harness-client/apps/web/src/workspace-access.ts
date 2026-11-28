import type { BrowserDeviceKeys } from '@langbot-harness/core/device-keys';
import type { BoundInstance } from './registry';

export type WorkspaceOption = { id: string; label: string };
export type EnrolledDevice = NonNullable<Awaited<ReturnType<BrowserDeviceKeys['load']>>>;

/** One authenticated account on one enrolled instance. Tokens stay in core. */
export interface WorkspaceAccess {
  listWorkspaces(signal: AbortSignal): Promise<readonly WorkspaceOption[]>;
  listProcessors(workspaceId: string, signal: AbortSignal): Promise<readonly WorkspaceOption[]>;
  selectProcessor(workspaceId: string, processorId: string, signal: AbortSignal): Promise<void>;
  close(): void;
}

/** The client adapter must use the pinned encrypted RPC, with no HTTP credential fallback. */
export interface WorkspaceAccessClient {
  signIn(input: {
    instance: BoundInstance;
    device: EnrolledDevice;
    email: string;
    password: string;
    signal: AbortSignal;
  }): Promise<WorkspaceAccess>;
}
