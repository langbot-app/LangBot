import { backendClient, systemInfo } from '@/app/infra/http';

/**
 * Record how the quick start ended and forget its progress, so re-entering it
 * starts fresh. Only the first ending is recorded.
 */
export async function leaveWizard(status: 'skipped' | 'completed') {
  if (systemInfo.wizard_status === 'none') {
    await backendClient.updateWizardStatus(status);
    systemInfo.wizard_status = status;
  }
  await backendClient.saveWizardProgress({
    step: 0,
    selected_scenario: null,
    selected_adapter: null,
    created_bot_uuid: null,
    created_pipeline_uuid: null,
    bot_saved: false,
    selected_runner: null,
  });
  systemInfo.wizard_progress = null;
}
