import type { CurrentWorkspace } from '@/app/infra/entities/workspace';

// Setup creates resources and saves shared Workspace progress.
export function canStartWizard(workspace: CurrentWorkspace | null | undefined) {
  return (
    !!workspace?.permissions.includes('workspace.update') &&
    workspace.permissions.includes('resource.manage')
  );
}
