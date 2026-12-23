export default {
  managerRequired:
    'Managing plugin permissions requires resource.manage. Only accounts can confirm grants; API keys can only revoke existing grants.',
  title: 'Plugin permissions',
  compatibilityNote:
    "This plugin doesn't declare the permissions it needs. For backward compatibility it gets the legacy plugin capabilities below, which you can turn off one by one.",
  statusPending: 'Needs approval',
  statusNone: 'No permissions needed',
  grant: 'Grant',
  pendingHint: 'The plugin stays disabled until you grant its permissions.',
  confirmTitle: 'Grant plugin permissions',
  highlightedList: 'Heads up: {{items}}',
  listSeparator: ', ',
  grantCount: 'Grant {{count}}',
  undeclared: 'Undeclared permissions',
  pending: 'Permission confirmation required',
  saved: 'Permissions saved',
  failed: 'Unable to update permissions',
  retry: 'Retry',
  revoke: 'Revoke',
  dangerous: 'Dangerous',
  sendsMessages: 'Sends bot messages',
  sameAs: 'Same as workspace operations {{operations}}',
  requires: 'Requires {{permissions}}',
  review: 'Review',
  reviewLabel: 'Review permissions',
  confirmDescription:
    'Grant the selected permissions to this plugin installation. Dangerous permissions and bot messaging are highlighted.',
  grantInPlugin: 'Grant this operation in plugin permissions first',
  workspaceOperations: 'Workspace operations',
  capabilities: 'Plugin capabilities',
  granted: 'Granted',
  grantedCount: '{{granted}} of {{total}} granted',
  empty: 'This plugin does not request any permissions.',
  pendingCount: 'Waiting for confirmation: {{count}}',
  searchPlaceholder: 'Search by name or ID…',
  selectAll: 'Select all',
  noResults: 'No matching permissions',
  willGrant: 'Grant',
  willRevoke: 'Revoke',
  selectedCount: '{{count}} selected',
  pendingChanges: '+{{added}} granted, −{{removed}} revoked',
  newGrants: '{{count}} permissions will be granted',
  alsoRevoking: 'Also revoking {{count}}.',
  capabilityGroup: {
    bot: 'Bots',
    models: 'Models',
    knowledge: 'Knowledge',
    storage: 'Storage',
    extensions: 'Plugins & MCP',
    runtime: 'Runtime',
    other: 'Other',
  },
  capability: {
    langbot_info: {
      label: 'LangBot version',
      description: 'Read the LangBot version',
    },
    bot_read: {
      label: 'Read bots',
      description: 'List bots and read bot details',
    },
    agent_context_query: {
      label: 'Read the current retrieval query',
      description:
        'Read the question or task summary, verified chat identity and IDs of the plugin’s authorized knowledge bases for this turn.',
    },
    agent_context: {
      label: 'Agent context',
      description:
        'Add a short, per-turn system context for an Agent. Does not grant tool access.',
    },
    bot_message_send: {
      label: 'Send bot messages',
      description: 'Send messages through Workspace bots',
    },
    bot_platform_api: {
      label: 'Platform API',
      description: 'Call raw IM platform APIs through a bot',
    },
    models_read: {
      label: 'Read models',
      description: 'List configured models',
    },
    models_invoke: {
      label: 'Invoke models',
      description: 'Call LLM, embedding and rerank models',
    },
    storage_plugin: {
      label: 'Plugin storage',
      description: "Read and write this plugin's own storage",
    },
    storage_workspace: {
      label: 'Workspace storage',
      description: 'Read and write storage shared across the Workspace',
    },
    knowledge_read: {
      label: 'Read knowledge',
      description: 'List and retrieve knowledge bases',
    },
    knowledge_vector: {
      label: 'Vector store',
      description: 'Write, search and delete vectors',
    },
    knowledge_parser: {
      label: 'Document parsers',
      description: 'List and invoke document parsers',
    },
    config_read: {
      label: 'Read config files',
      description: 'Read uploaded plugin config files',
    },
    plugin_tools: {
      label: 'Plugin tools',
      description: 'List and call tools of other plugins',
    },
    mcp: { label: 'MCP', description: 'Call MCP tools and read MCP resources' },
    sandbox: {
      label: 'Sandbox',
      description: 'Acquire and run code in a Box sandbox',
    },
    schedule_plugin_tools: {
      label: 'Plugin tools for scheduled tasks',
      description:
        'Let scheduled Agents use explicitly selected tools from the specified plugins. Each tool runs with the permissions granted to its plugin.',
    },
    schedule_sandbox: {
      label: 'Sandbox tools for scheduled tasks',
      description:
        'Let the plugin schedule Agents to run commands or work with files using approved tools in an isolated sandbox. This grants no direct sandbox access to the plugin.',
    },
    plugin_read: {
      label: 'Read plugins',
      description: 'List installed plugins and commands',
    },
  },
};
