export default {
  title: 'Webhook URLs',
  description:
    'External systems can push events to these URLs, and the plugin can then message users proactively. The URLs are public; the plugin verifies each caller.',
  loadFailed: 'Failed to load webhook URLs',
  prefixHint:
    'The URL prefix comes from api.webhook_prefix; make sure external systems can reach it.',
  copy: 'Copy URL',
  deliveries: 'Recent requests',
  noDeliveries: 'No requests received yet.',
  stats24h: 'Last 24 h: {{ok}} succeeded · {{failed}} failed',
  lastAt: 'Last request {{time}}',
  refresh: 'Refresh',
  loadMore: 'Load more',
  failedOnly: 'Failed only',
  sentCount: '{{count}} message(s) sent',
  openInMonitoring: 'View in Monitoring',
  deliveriesFailed: 'Failed to load requests',
};
