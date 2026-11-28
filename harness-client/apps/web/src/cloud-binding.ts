import { beginSpaceEnrollment } from '@langbot-harness/core/password-enrollment';

/** Cloud supplies a verified Core instance origin from its Space-authorized directory entry. */
export class CloudSpaceEnrollment {
  start(input: { origin: string; instanceId: string; signal: AbortSignal }) {
    return beginSpaceEnrollment(input);
  }
}
