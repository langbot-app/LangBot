export default {
  status: 'Unloaded (idle)',
  allPlugins: 'All unloaded plugins',
  policyTitle_one: 'Plugins are unloaded after {{count}} idle day',
  policyTitle_other: 'Plugins are unloaded after {{count}} idle days',
  policyDescription_one:
    'If none of your bots receive a message for {{count}} day in a row, every plugin in this Workspace is stopped and uninstalled. Settings and data are kept, and you can reinstall them at any time.',
  policyDescription_other:
    'If none of your bots receive a message for {{count}} days in a row, every plugin in this Workspace is stopped and uninstalled. Settings and data are kept, and you can reinstall them at any time.',
  policyEta:
    'Based on the latest activity, the next cleanup is expected {{relative}} ({{time}}).',
  policyDue:
    'This Workspace has reached the idle limit; plugins will be unloaded at the next cleanup unless a message arrives.',
  paidPlansUnaffected: ' Paid plans are not affected.',
  upgradePlan: 'Upgrade plan',
  summaryTitle_one: '{{count}} plugin was unloaded due to inactivity',
  summaryTitle_other: '{{count}} plugins were unloaded due to inactivity',
  summaryDescription:
    'No messages were received for {{days}} days. Settings and data are kept; reinstall to use them again.',
  restoreAll: 'Restore all',
  restore: 'Reinstall',
  bannerTitle_one: '{{count}} plugin was unloaded due to inactivity',
  bannerTitle_other: '{{count}} plugins were unloaded due to inactivity',
  bannerDescription:
    'On {{time}}, after {{days}} days without messages, the plugins in this Workspace were stopped and uninstalled. Their settings and data are kept.',
  goRestore: 'Go to restore',
  dismiss: 'Dismiss',
  dismissFailed: 'Could not dismiss the notice',
  detailDescription:
    'This plugin is not running. Reinstall it to use it again.',
  reasonLabel: 'Reason',
  timeLabel: 'Unloaded at',
  reasonIdle_one: 'No messages received for {{count}} day',
  reasonIdle_other: 'No messages received for {{count}} days',
  reasonIdleGeneric: 'The Workspace was idle',
  reasonOther: 'Unloaded by the system',
  dataKept:
    'Settings, permissions and stored data are kept. Reinstalling restores the plugin as it was.',
  docsUnavailable:
    'Documentation is available after the plugin is reinstalled.',
  restoreTitle: 'Reinstalling {{name}}',
  restoreAllTitle: 'Reinstalling unloaded plugins',
  restoringStage: 'Preparing the runtime environment',
  restoreComplete: 'Plugin reinstalled',
  restoreCompleteDescription:
    'Settings and data were restored. The idle timer starts again now.',
  restoreSuccess: 'Plugin reinstalled',
  restoreFailed: 'Failed to reinstall the plugin.',
};
